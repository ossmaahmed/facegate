import datetime as dt
import json
import logging

from django.conf import settings
from django.db import connection
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from . import face_client
from .auth import admin_api, admin_page, credentials_ok
from .models import Employee
from .services import audit, day_summary, employee_rows, record_attendance

log = logging.getLogger(__name__)


def _json_body(request):
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _valid_image(data):
    img = data.get("image_b64") if data else None
    return isinstance(img, str) and 0 < len(img) <= settings.MAX_IMAGE_B64_BYTES


def _parse_day(value):
    """A YYYY-MM-DD query parameter, or today when absent or malformed."""
    if not value:
        return None
    try:
        day = dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if day > timezone.localdate():
        return None
    return day


@require_GET
def health(request):
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
    except Exception as exc:  # the probe only needs to know it is up
        log.warning("health check failed: %s", exc)
        return JsonResponse({"status": "error"}, status=503)
    return JsonResponse({"status": "ok"})


def home(request):
    return redirect("/kiosk")


@ensure_csrf_cookie
def kiosk(request):
    return render(request, "attendance/kiosk.html")


@ensure_csrf_cookie
@admin_page
def enroll_page(request):
    return render(request, "attendance/enroll.html")


@ensure_csrf_cookie
def admin_login(request):
    error = ""
    if request.method == "POST":
        if credentials_ok(request.POST.get("username", ""), request.POST.get("password", "")):
            request.session["is_admin"] = True
            audit("login_ok", request)
            nxt = request.GET.get("next", "/admin")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/admin")
        audit("login_fail", request, detail=request.POST.get("username", "")[:60])
        error = "Wrong username or password."
    return render(request, "attendance/admin_login.html", {"error": error})


@require_POST
def admin_logout(request):
    request.session.flush()
    return redirect("/admin/login")


@ensure_csrf_cookie
@admin_page
def admin_dashboard(request):
    day = _parse_day(request.GET.get("date"))
    return render(request, "attendance/admin.html", {
        "summary": day_summary(day),
        "employees": employee_rows(),
        "today": timezone.localdate().isoformat(),
        "admin_username": settings.ADMIN_USERNAME,
    })


@require_POST
def api_verify(request):
    data = _json_body(request)
    if not _valid_image(data):
        return JsonResponse({"match": False, "reason": "bad_image"}, status=400)

    try:
        result = face_client.verify(data["image_b64"])
    except face_client.FaceServiceError as exc:
        log.warning("face-service error on verify: %s", exc)
        audit("verify_error", request, detail=exc)
        return JsonResponse({"match": False, "reason": "face_service_down"}, status=502)

    if result.get("match"):
        try:
            score = float(result.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        record, status = record_attendance(result["employee_id"], score)
        if record is None:
            audit("verify_inactive", request, detail=str(result.get("employee_id")))
            return JsonResponse({
                "match": False,
                "reason": "inactive",
                "name": result.get("name"),
            })
        local = timezone.localtime(record.recorded_at)
        audit(
            "verify_duplicate" if status == "duplicate" else "verify_match",
            request,
            employee=record.employee,
            detail=f"{record.kind} score={result.get('score')}",
        )
        return JsonResponse({
            "match": True,
            "duplicate": status == "duplicate",
            "employee_id": record.employee_id,
            "name": record.employee.name,
            "kind": record.kind,
            "time": local.strftime("%H:%M"),
            "date": local.strftime("%Y-%m-%d"),
            "late": record.is_late,
            "score": result.get("score"),
        })

    # no_face, no_employees (nobody enrolled yet) or a below-threshold score.
    reason = result.get("reason") or "no_match"
    audit("verify_no_match", request, detail=f"score={result.get('score')} reason={reason}")
    return JsonResponse({"match": False, "reason": reason, "score": result.get("score")})


@require_POST
@admin_api
def api_enroll(request):
    data = _json_body(request)
    name = (data or {}).get("name", "")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
        return JsonResponse({"error": "name is required (max 120 characters)"}, status=400)
    if not _valid_image(data):
        return JsonResponse({"error": "image_b64 is required"}, status=400)
    name = name.strip()
    employee = Employee.objects.create(name=name)
    try:
        face_client.enroll(employee.id, name, data["image_b64"])
    except face_client.FaceServiceError as exc:
        employee.delete()
        audit("enroll_failed", request, detail=f"{name}: {exc}")
        if exc.status == 422:
            return JsonResponse({
                "error": "no_face",
                "message": "No face found in that photo. Try again facing the camera in good light.",
            }, status=422)
        return JsonResponse({"error": "face_service_unavailable"}, status=502)
    audit("enroll", request, employee=employee, detail=name)
    return JsonResponse({"ok": True, "employee_id": employee.id, "name": name})


@require_GET
@admin_api
def api_summary(request):
    return JsonResponse(day_summary(_parse_day(request.GET.get("date"))))


@require_GET
@admin_api
def api_employees(request):
    rows = Employee.objects.order_by("name").values("id", "name", "active", "created_at")
    return JsonResponse({"employees": list(rows)})


@require_POST
@admin_api
def api_deactivate(request, employee_id):
    employee = Employee.objects.filter(id=employee_id).first()
    if employee is None:
        return JsonResponse({"error": "not_found"}, status=404)
    employee.active = False
    employee.save(update_fields=["active"])
    audit("deactivate", request, employee=employee, detail=employee.name)
    return JsonResponse({"ok": True, "active": False})


@require_POST
@admin_api
def api_activate(request, employee_id):
    employee = Employee.objects.filter(id=employee_id).first()
    if employee is None:
        return JsonResponse({"error": "not_found"}, status=404)
    employee.active = True
    employee.save(update_fields=["active"])
    audit("activate", request, employee=employee, detail=employee.name)
    return JsonResponse({"ok": True, "active": True})
