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
from .auth import admin_api, admin_page, credentials_ok, current_employee, employee_page, is_admin, next_url
from .models import Employee
from .services import (
    audit,
    break_label,
    create_employee,
    day_summary,
    decide_leave,
    archived_employees,
    delete_employee,
    employee_by_login,
    employee_leave_rows,
    employee_rows,
    employee_today,
    leave_rows,
    month_summary,
    record_attendance,
    rename_employee,
    request_leave,
    reset_password,
    save_schedule,
    schedule_edit_rows,
    schedule_payload,
    sign_in_problem,
    shift_label,
)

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
    """A YYYY-MM-DD query parameter, or None when absent or malformed."""
    if not value:
        return None
    try:
        day = dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if day > timezone.localdate():
        return None
    return day


def _parse_month(value):
    """A YYYY-MM query parameter as (year, month), or None."""
    if not value:
        return None
    try:
        year, month = (int(part) for part in value.split("-")[:2])
        dt.date(year, month, 1)
    except (TypeError, ValueError):
        return None
    return year, month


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
    if current_employee(request) is not None:
        return redirect("/me")
    return redirect("/kiosk")


@ensure_csrf_cookie
def kiosk(request):
    payload = schedule_payload()
    return render(request, "attendance/kiosk.html", {
        "shift": shift_label(payload),
        "break_window": break_label(payload),
    })


@ensure_csrf_cookie
@admin_page
def enroll_page(request):
    return render(request, "attendance/enroll.html")


@ensure_csrf_cookie
def admin_login(request):
    """The owner's own sign-in page.

    Employee logins are refused here on purpose: employees sign in at /login, so an
    employee who lands on this page cannot get past it.
    """
    if is_admin(request):
        return redirect(next_url(request, "/admin"))
    error = ""
    if request.method == "POST":
        username = request.POST.get("username", "")
        password = request.POST.get("password", "")
        if credentials_ok(username, password):
            request.session.flush()
            request.session["is_admin"] = True
            audit("login_ok", request)
            return redirect(next_url(request, "/admin"))
        audit("login_fail", request, detail=username[:60])
        error = "Wrong username or password."
    return render(request, "attendance/admin_login.html", {"error": error})


@ensure_csrf_cookie
def employee_login(request):
    """The employee's own sign-in page.

    It always shows the employee card, even while an owner session is open, so /login
    and /admin can be used side by side in one browser. Signing in as an employee
    replaces the session; owner credentials typed here still reach the dashboard, so an
    owner who lands on this page is not stranded.
    """
    if current_employee(request) is not None:
        return redirect("/me")
    error = ""
    if request.method == "POST":
        username = request.POST.get("username", "")
        password = request.POST.get("password", "")
        employee = employee_by_login(username, password)
        if employee is not None:
            request.session.flush()
            request.session["employee_id"] = employee.id
            audit("login_employee", request, employee=employee, detail=employee.name)
            return redirect("/me")
        if credentials_ok(username, password):
            request.session.flush()
            request.session["is_admin"] = True
            audit("login_ok", request)
            return redirect("/admin")
        audit("login_fail", request, detail=username[:60])
        error = sign_in_problem(username, password)
    return render(request, "attendance/employee_login.html", {"error": error})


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
        "leave_requests": leave_rows(pending_only=True),
        "today": timezone.localdate().isoformat(),
        "admin_username": settings.ADMIN_USERNAME,
    })


@ensure_csrf_cookie
@admin_page
def schedule_page(request):
    rows = schedule_edit_rows()
    return render(request, "attendance/schedule.html", {
        "rows": rows,
        "grace_minutes": rows[0]["grace_minutes"] if rows else 0,
        "today": day_summary(),
        "weekday_today": timezone.localdate().weekday(),
        "admin_username": settings.ADMIN_USERNAME,
    })


@require_POST
@admin_api
def api_schedule(request):
    data = _json_body(request)
    if not data or not isinstance(data.get("rows"), list):
        return JsonResponse({"error": "rows_required"}, status=400)
    grace = data.get("grace_minutes")
    if grace is not None:
        try:
            grace = int(grace)
        except (TypeError, ValueError):
            return JsonResponse({"error": "grace_not_a_number"}, status=400)
        if not 0 <= grace <= 240:
            return JsonResponse({"error": "grace_out_of_range"}, status=400)
    problems = save_schedule(data["rows"], grace)
    if problems:
        return JsonResponse({"error": "invalid", "problems": problems}, status=400)
    audit("schedule_saved", request, detail=f"grace={grace}")
    return JsonResponse({"ok": True, "rows": schedule_edit_rows()})


@require_POST
@employee_page
def api_leave(request):
    data = _json_body(request) or {}
    employee = current_employee(request)
    try:
        day = dt.date.fromisoformat(str(data.get("day") or ""))
    except (TypeError, ValueError):
        return JsonResponse({"error": "bad_day", "message": "Pick a day."}, status=400)
    note = str(data.get("note") or "").strip()[:200]
    leave, problem = request_leave(employee, day, note)
    if problem:
        return JsonResponse({"error": "not_allowed", "message": problem}, status=400)
    audit("leave_requested", request, employee=employee, detail=str(day))
    return JsonResponse({"ok": True, "id": leave.id, "status": leave.status,
                         "message": "Asked. Your admin decides."})


@require_POST
@admin_api
def api_leave_decide(request, leave_id):
    data = _json_body(request) or {}
    decision = data.get("decision")
    if decision not in ("approve", "reject"):
        return JsonResponse({"error": "decision_required"}, status=400)
    leave, problem = decide_leave(leave_id, decision == "approve")
    if leave is None:
        return JsonResponse({"error": "not_found", "message": problem}, status=404)
    audit("leave_" + decision, request, employee=leave.employee, detail=leave.day.isoformat())
    return JsonResponse({
        "ok": True,
        "status": leave.status,
        "message": problem or f"{decision}d for {leave.employee.name}.",
    })


@ensure_csrf_cookie
@employee_page
def me_page(request):
    employee = current_employee(request)
    month = _parse_month(request.GET.get("month"))
    day = _parse_day(request.GET.get("day"))
    if day is not None and month is None:
        # Searching a day shows the month that day belongs to.
        month = (day.year, day.month)
    year, month_number = month if month else (None, None)
    summary = month_summary(employee, year, month_number, searched_day=day)
    return render(request, "attendance/me.html", {
        "employee": employee,
        "summary": summary,
        "leave_requests": employee_leave_rows(employee),
        "today": employee_today(employee),
        "today_iso": timezone.localdate().isoformat(),
        "initials": "".join(part[0] for part in employee.name.split()[:2]).upper(),
    })


@require_POST
def api_verify(request):
    data = _json_body(request)
    frames = (data or {}).get("frames")
    if not isinstance(frames, list) or not 2 <= len(frames) <= settings.LIVENESS_FRAMES:
        return JsonResponse({"match": False, "reason": "bad_image"}, status=400)
    frames = [
        frame for frame in frames
        if isinstance(frame, str) and 0 < len(frame) <= settings.MAX_IMAGE_B64_BYTES
    ]
    if len(frames) < 2:
        return JsonResponse({"match": False, "reason": "bad_image"}, status=400)

    # The middle frame is the one the person is most likely to be looking straight ahead
    # in, so that is the frame the face is matched on.
    middle = frames[len(frames) // 2]
    try:
        result = face_client.verify(middle)
    except face_client.FaceServiceError as exc:
        log.warning("face-service error on verify: %s", exc)
        audit("verify_error", request, detail=exc)
        return JsonResponse({"match": False, "reason": "face_service_down"}, status=502)

    if result.get("match"):
        # A printed photo or a phone screen does not blink, so a face only counts once the
        # burst shows one. Checked after the match so a stranger is not asked to blink.
        try:
            live = face_client.liveness(frames)
        except face_client.FaceServiceError as exc:
            log.warning("face-service error on liveness: %s", exc)
            audit("liveness_error", request, detail=exc)
            return JsonResponse({"match": False, "reason": "face_service_down"}, status=502)
        if not live.get("blink"):
            audit("verify_no_blink", request, detail=str(result.get("employee_id")))
            return JsonResponse({
                "match": False,
                "reason": "no_blink",
                "name": result.get("name"),
                "message": "Blink once and look at the camera.",
            })

    if result.get("match"):
        try:
            score = float(result.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        # A signed-in employee can only record their own attendance.
        me = current_employee(request)
        if me is not None and me.id != result.get("employee_id"):
            audit("verify_wrong_employee", request, employee=me, detail=str(result.get("employee_id")))
            return JsonResponse({
                "match": False,
                "reason": "not_you",
                "message": "That is not the face on this account.",
            })
        record, status = record_attendance(result["employee_id"], score)
        if record is None and status == "done":
            employee = Employee.objects.filter(id=result["employee_id"]).first()
            audit("verify_refused", request, employee=employee, detail="already checked out")
            return JsonResponse({
                "match": True,
                "refused": True,
                "reason": "done",
                "employee_id": result["employee_id"],
                "name": result.get("name"),
                "message": "You are done for the day. See you tomorrow.",
            })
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
            "late_minutes": record.late_minutes,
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
    employee, password = create_employee(name)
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
    return JsonResponse({
        "ok": True,
        "employee_id": employee.id,
        "name": name,
        "username": employee.username,
        "password": password,
    })


@ensure_csrf_cookie
@admin_page
def archive_page(request):
    """Removed employees. Their attendance is never purged, so it stays readable here."""
    return render(request, "attendance/archive.html", {"rows": archived_employees()})


@ensure_csrf_cookie
@admin_page
def archive_employee(request, employee_id):
    employee = Employee.objects.filter(id=employee_id, deleted_at__isnull=False).first()
    if employee is None:
        return redirect("/admin/archive")
    month = _parse_month(request.GET.get("month"))
    year, month_number = month if month else (None, None)
    return render(request, "attendance/archive_employee.html", {
        "employee": employee,
        "summary": month_summary(employee, year, month_number),
        "removed_on": timezone.localtime(employee.deleted_at).strftime("%d %b %Y"),
    })


@require_GET
@admin_api
def api_summary(request):
    return JsonResponse(day_summary(_parse_day(request.GET.get("date"))))


@require_GET
@admin_api
def api_employees(request):
    rows = Employee.objects.filter(deleted_at__isnull=True).order_by("name").values(
        "id", "name", "active", "created_at", "username"
    )
    return JsonResponse({"employees": list(rows)})


@require_POST
@admin_api
def api_deactivate(request, employee_id):
    employee = Employee.objects.filter(id=employee_id, deleted_at__isnull=True).first()
    if employee is None:
        return JsonResponse({"error": "not_found"}, status=404)
    employee.active = False
    employee.save(update_fields=["active"])
    audit("deactivate", request, employee=employee, detail=employee.name)
    return JsonResponse({"ok": True, "active": False})


@require_POST
@admin_api
def api_activate(request, employee_id):
    employee = Employee.objects.filter(id=employee_id, deleted_at__isnull=True).first()
    if employee is None:
        return JsonResponse({"error": "not_found"}, status=404)
    employee.active = True
    employee.save(update_fields=["active"])
    audit("activate", request, employee=employee, detail=employee.name)
    return JsonResponse({"ok": True, "active": True})


@require_POST
@admin_api
def api_rename(request, employee_id):
    """Change an employee's name. Their history follows the account."""
    employee = Employee.objects.filter(id=employee_id, deleted_at__isnull=True).first()
    if employee is None:
        return JsonResponse({"error": "not_found"}, status=404)
    try:
        payload = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "bad_json"}, status=400)
    name = (payload.get("name") or "").strip()
    if not name:
        return JsonResponse({"error": "name_required"}, status=400)
    old = employee.name
    rename_employee(employee, name)
    audit("rename", request, employee=employee, detail=f"{old} -> {employee.name}")
    return JsonResponse({"ok": True, "id": employee.id, "name": employee.name})


@require_POST
@admin_api
def api_delete(request, employee_id):
    """Delete an employee: the account and the access go, the attendance history stays."""
    employee = Employee.objects.filter(id=employee_id, deleted_at__isnull=True).first()
    if employee is None:
        return JsonResponse({"error": "not_found"}, status=404)
    name = employee.name
    delete_employee(employee)
    audit("delete", request, detail=name)
    return JsonResponse({"ok": True, "deleted": True})


@require_POST
@admin_api
def api_reset_password(request, employee_id):
    employee = Employee.objects.filter(id=employee_id).first()
    if employee is None:
        return JsonResponse({"error": "not_found"}, status=404)
    password = reset_password(employee)
    audit("password_reset", request, employee=employee, detail=employee.name)
    return JsonResponse({
        "ok": True,
        "name": employee.name,
        "username": employee.username,
        "password": password,
        "active": employee.active,
    })
