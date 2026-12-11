import base64
import binascii
import datetime as dt
import json
import logging
import secrets

from django.conf import settings
from django.core import signing
from django.db import connection
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from . import face_client
from .auth import (
    admin_api,
    admin_page,
    credentials_ok,
    current_employee,
    employee_api,
    employee_page,
    forget_employee,
    is_admin,
    next_url,
    remember_employee,
)
from .models import AttendanceRecord, Employee, FixRequest
from .services import (
    day_guide,
    request_early_leave,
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
    earliest_check_in,
    edit_leave,
    leave_recent_rows,
    leave_row,
    leave_rows,
    month_summary,
    owner_week_summary,
    punch_panel,
    punch_receipt,
    punch_rows,
    punch_state,
    record_punch,
    request_fix,
    undo_punch,
    UNDO_SECONDS,
    decide_fix,
    fix_request_rows,
    remove_photo,
    rename_employee,
    request_leave,
    reset_password,
    save_schedule,
    schedule_edit_rows,
    schedule_payload,
    sign_in_problem,
    shift_label,
    week_summary,
    withdraw_leave,
)

log = logging.getLogger(__name__)


def _leave_row_for(leave):
    """One leave row's labels, the same way the list builds them."""
    return leave_row(leave)


def _json_body(request):
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


ENROLL_MESSAGES = {
    "no_face": "No face found in that photo. Face the camera in good light and try again.",
    "too_small": "That face is too small in the frame. Move closer to the camera and try again.",
    "many_faces": "More than one person is in that photo. Take it with only the employee in front of the camera.",
    "blurry": "That photo is blurred. Hold still for a moment, then take it again.",
    "unclear": "That face is not clear enough. Face the camera straight on, in good light.",
}


def _enroll_message(exc):
    """What to tell the owner when the face-service refuses a photo."""
    code = str(exc).strip()
    return ENROLL_MESSAGES.get(
        code, "That photo cannot be used. Try again with the employee facing the camera."
    )


def _photo_value(saved, fallback_b64):
    """The face the service kept, so the owner can check it took the right person."""
    crop = (saved or {}).get("crop_b64")
    return "data:image/jpeg;base64," + (crop or fallback_b64)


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


def _parse_any_day(value):
    """A YYYY-MM-DD query parameter, future allowed, or None when absent or malformed.

    The week arrows have to reach a week that has not happened yet - a request he made
    for next month sits there - so this cannot borrow _parse_day's "never after today"
    rule. _parse_day stays as it is for the owner's day view.
    """
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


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
    return JsonResponse({
        "status": "ok",
        "liveness": "on" if settings.LIVENESS_ENABLED else "off",
    })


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
        # The kiosk only mentions the head turn when the turn is actually asked for.
        "liveness": settings.LIVENESS_ENABLED,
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
            # Rotate the session key without erasing anything else this browser holds.
            request.session.cycle_key()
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
            audit("login_employee", request, employee=employee, detail=employee.name)
            return remember_employee(redirect("/me"), employee.id)
        if credentials_ok(username, password):
            request.session.cycle_key()
            request.session["is_admin"] = True
            audit("login_ok", request)
            return redirect("/admin")
        audit("login_fail", request, detail=username[:60])
        error = sign_in_problem(username, password)
    return render(request, "attendance/employee_login.html", {"error": error})


@require_POST
def employee_logout(request):
    """Sign out of My attendance only: the owner's session in this browser stays."""
    return forget_employee(redirect("/login"))


@require_POST
def admin_logout(request):
    request.session.flush()
    return redirect("/admin/login")


@ensure_csrf_cookie
@admin_page
def admin_dashboard(request):
    view = "week" if request.GET.get("view") == "week" else "day"
    day = _parse_day(request.GET.get("date"))
    today = timezone.localdate()
    week = None
    if view == "week":
        anchor = _parse_any_day(request.GET.get("week")) or day or today
        week = owner_week_summary(anchor)
        # Day is one click away, and it lands where the week starts: on a past week that
        # is its Monday, on a future week it is today, because a day cannot be ahead.
        day_link = min(dt.date.fromisoformat(week["week_start"]), today)
    else:
        day_link = day or today
    return render(request, "attendance/admin.html", {
        "view": view,
        "week": week,
        "anchor": day_link.isoformat(),
        "summary": day_summary(day),
        "employees": employee_rows(),
        "leave_requests": leave_rows(pending_only=True),
        "leave_recent": leave_recent_rows(),
        "fix_requests": fix_request_rows(pending_only=True),
        "fix_decided": fix_request_rows(answered_only=True)[:6],
        "early_leave_requests": fix_request_rows(pending_only=True, kind=FixRequest.EARLY_LEAVE),
        "early_leave_decided": fix_request_rows(answered_only=True, kind=FixRequest.EARLY_LEAVE)[:4],
        "today": today.isoformat(),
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
@employee_api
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
@employee_api
def api_leave_edit(request, leave_id):
    """Change the day or the reason on one of the employee's own waiting requests."""
    data = _json_body(request) or {}
    employee = current_employee(request)
    try:
        day = dt.date.fromisoformat(str(data.get("day") or ""))
    except (TypeError, ValueError):
        return JsonResponse({"error": "bad_day", "message": "Pick a day."}, status=400)
    note = str(data.get("note") or "").strip()[:200]
    leave, problem = edit_leave(employee, leave_id, day, note)
    if leave is None:
        # Not on this employee's list answers like a missing row: an id from someone
        # else's list must not tell them whether it exists.
        status = 404 if problem == "That request is not on your list." else 400
        return JsonResponse({"error": "not_allowed", "message": problem}, status=status)
    audit("leave_edited", request, employee=employee, detail=f"{leave.id} {leave.day}")
    row = _leave_row_for(leave)
    return JsonResponse({
        "ok": True,
        "id": leave.id,
        "day": leave.day.isoformat(),
        "day_label": row["day_label"],
        "meta": row["meta"],
        "status": leave.status,
        "message": "Updated. Still waiting for your admin.",
    })


@require_POST
@employee_api
def api_leave_withdraw(request, leave_id):
    """Take back one of the employee's own waiting requests. It stays visible as withdrawn."""
    employee = current_employee(request)
    leave, problem = withdraw_leave(employee, leave_id)
    if leave is None:
        status = 404 if problem == "That request is not on your list." else 400
        return JsonResponse({"error": "not_allowed", "message": problem}, status=status)
    audit("leave_withdrawn", request, employee=employee, detail=f"{leave.id} {leave.day}")
    return JsonResponse({
        "ok": True,
        "id": leave.id,
        "status": leave.status,
        "status_label": leave.get_status_display(),
        "message": "Cancelled. Your admin sees it as withdrawn.",
    })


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
        "message": problem or f"{'approved' if decision == 'approve' else 'rejected'} for {leave.employee.name}.",
    })


def _me_page_context(request, active):
    """The pieces every page of the employee's own area shares.

    The employee's pages read the session, never an id in the URL, so the sidebar and the
    card can never be about two different people.
    """
    employee = current_employee(request)
    return {
        "employee": employee,
        "initials": "".join(part[0] for part in employee.name.split()[:2]).upper(),
        "active": active,
    }


@ensure_csrf_cookie
@employee_page
def me_page(request):
    """The card: today, one number, one button. The week and the rest are pages beside it."""
    context = _me_page_context(request, "attendance")
    context.update({
        "guide": day_guide(context["employee"]),
        "leave_reasons": FixRequest.LEAVE_REASONS,
    })
    return render(request, "attendance/me.html", context)


@ensure_csrf_cookie
@employee_page
def me_week_page(request):
    """The employee's own week, on its own page, reached from the sidebar."""
    context = _me_page_context(request, "week")
    day = _parse_any_day(request.GET.get("day"))
    week = _parse_any_day(request.GET.get("week"))
    # A picked day wins over a week: it is the more specific request.
    summary = week_summary(
        context["employee"], anchor=day or week or timezone.localdate(), picked_day=day
    )
    totals = summary["totals"]
    worked = totals["worked"]
    # The line the card used to carry under the strip: how many days, how many hours.
    summary["week_label"] = f"· {worked} day{'' if worked == 1 else 's'} · {totals['net']}"
    context["summary"] = summary
    return render(request, "attendance/me_week.html", context)


@ensure_csrf_cookie
@employee_page
def me_days_off_page(request):
    """Days off: ask for one, and see what the owner answered."""
    context = _me_page_context(request, "days-off")
    context.update({
        "leave_requests": employee_leave_rows(context["employee"]),
        "today_iso": timezone.localdate().isoformat(),
    })
    return render(request, "attendance/me_days_off.html", context)


@ensure_csrf_cookie
@employee_page
def me_punches_page(request):
    """Today's punches, and the fix that asks the owner about one of them."""
    context = _me_page_context(request, "punches")
    context.update({
        "punches": punch_rows(context["employee"]),
        "fix_reasons": FixRequest.REASONS,
    })
    return render(request, "attendance/me_punches.html", context)


LIVENESS_TOKEN_SALT = "facegate-liveness"
UNDO_SALT = "facegate-undo"
TURN_PASS_SALT = "facegate-turn-pass"
# Long enough for the person to read the panel and choose a punch, short enough that a
# pass cannot be replayed later. Nothing is recorded until they choose.
TURN_PASS_MAX_AGE = 120
TURN_WORDS = {
    "left": "Turn your head to your left.",
    "right": "Turn your head to your right.",
}
# Long enough for a slow blink and a second try, short enough that a face seen a minute
# ago is not a licence to record a scan now.
LIVENESS_TOKEN_MAX_AGE = 120


def _gap_ms(data):
    """The burst spacing the page measured, or None when it did not say."""
    value = (data or {}).get("gap_ms")
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return value if 10 <= value <= 2000 else None


def _turn_note(report):
    """What the detector measured, in one plain line, for the person and the log.

    best_turn against needed separates "the head barely moved" (a threshold that is too
    high, or a face the detector lost) from "the head turned the other way" (which would
    mean the direction is wired backwards) and from "no face at all".
    """
    report = report or {}
    reason = report.get("reason") or ""
    seen = report.get("seen")
    frames = report.get("frames")
    best = report.get("best_turn")
    needed = report.get("needed")
    if reason == "no_face" and seen is not None:
        return f"The camera found a face in {seen} of {frames if frames is not None else '?'} frames."
    if reason == "frozen":
        return "The camera saw no movement at all in that burst."
    if reason == "not_facing":
        return "The head was already turned when the camera looked."
    if reason == "wrong_way":
        return "The head turned the other way."
    if isinstance(best, (int, float)) and isinstance(needed, (int, float)):
        where = f", {seen}/{frames} frames with a face" if seen is not None else ""
        span = report.get("span")
        moved = f", it moved {span:.2f} in all" if isinstance(span, (int, float)) else ""
        return f"Head turn measured {best:.2f}, needs {needed:.2f}{where}{moved}."
    return ""


def _clock(value):
    """HH:MM for a time, or an empty string when there is none."""
    return value.strftime("%H:%M") if value else ""


def _score_of(result):
    try:
        return float(result.get("score") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _live_token(employee_id, score, direction):
    """A short-lived proof that this server matched that face and asked for that turn."""
    return signing.dumps(
        {"employee_id": employee_id, "score": score, "direction": direction},
        salt=LIVENESS_TOKEN_SALT,
    )


def _read_live_token(token):
    """(employee_id, score, direction) from a token we minted, or Nones when it is not ours."""
    if not isinstance(token, str) or not token:
        return None, 0.0, None
    try:
        data = signing.loads(token, salt=LIVENESS_TOKEN_SALT, max_age=LIVENESS_TOKEN_MAX_AGE)
    except signing.BadSignature:
        return None, 0.0, None
    try:
        direction = str(data["direction"])
        if direction not in TURN_WORDS:
            raise ValueError("unknown direction")
        return int(data["employee_id"]), float(data.get("score") or 0.0), direction
    except (KeyError, TypeError, ValueError):
        return None, 0.0, None


def _pass_token(employee_id, score):
    """The only thing /api/record accepts: proof that a burst passed the turn check."""
    return signing.dumps({"employee_id": employee_id, "score": score}, salt=TURN_PASS_SALT)


def _read_pass_token(token):
    """(employee_id, score) from a turn pass, or (None, 0.0)."""
    if not isinstance(token, str) or not token:
        return None, 0.0
    try:
        data = signing.loads(token, salt=TURN_PASS_SALT, max_age=TURN_PASS_MAX_AGE)
    except signing.BadSignature:
        return None, 0.0
    try:
        return int(data["employee_id"]), float(data.get("score") or 0.0)
    except (KeyError, TypeError, ValueError):
        return None, 0.0


def _burst_frames(data):
    """The frames of a scan burst, or None when the request does not carry a usable one."""
    frames = (data or {}).get("frames")
    if not isinstance(frames, list) or not 2 <= len(frames) <= settings.LIVENESS_FRAMES:
        return None
    frames = [
        frame for frame in frames
        if isinstance(frame, str) and 0 < len(frame) <= settings.MAX_IMAGE_B64_BYTES
    ]
    if len(frames) < 2:
        return None
    return frames


def _punch_token(employee_id, score):
    """Proof that this server matched that face a moment ago, for the punch call."""
    return _pass_token(employee_id, score)


def _undo_token(record):
    """A one-punch, one-minute permission to take a punch back."""
    return signing.dumps(
        {"record_id": record.id, "employee_id": record.employee_id},
        salt=UNDO_SALT,
    )


def _read_undo_token(token):
    if not isinstance(token, str) or not token:
        return None, None
    try:
        data = signing.loads(token, salt=UNDO_SALT, max_age=UNDO_SECONDS)
    except signing.BadSignature:
        return None, None
    try:
        return int(data["record_id"]), int(data["employee_id"])
    except (KeyError, TypeError, ValueError):
        return None, None


def _identity_response(request, employee_id, score):
    """The face is known: hand back who it is and what they can do. Nothing is written."""
    me = current_employee(request)
    if me is not None and me.id != employee_id:
        audit("verify_wrong_employee", request, employee=me, detail=str(employee_id))
        return JsonResponse({
            "match": False,
            "reason": "not_you",
            "message": "That is not the face on this account.",
        })
    employee = Employee.objects.filter(
        id=employee_id, active=True, deleted_at__isnull=True
    ).first()
    if employee is None:
        audit("verify_inactive", request, detail=str(employee_id))
        return JsonResponse({"match": False, "reason": "inactive"})
    audit("verify_match", request, employee=employee, detail=f"score={score}")
    return JsonResponse({
        "match": True,
        "employee_id": employee.id,
        "name": employee.name,
        "score": score,
        "token": _punch_token(employee.id, score),
        "panel": punch_panel(employee),
    })


@require_GET
def api_me_today(request):
    """Today's hours as the admin last saved them, for the employee page to repaint itself.

    The schedule is read live on every request, so the page does not need a reload to see
    a change the admin just saved: it asks again and swaps the lines in place.
    """
    employee = current_employee(request)
    if employee is None:
        return JsonResponse({"error": "unauthorized"}, status=401)
    today = employee_today(employee)
    detail = today["detail"]
    return JsonResponse({
        "guide": day_guide(employee),
        "now": timezone.localtime().strftime("%H:%M:%S"),
        "panel": punch_panel(employee),
        "punches": punch_rows(employee),
        "shift": today["shift"],
        "break_window": today["break_window"] or "",
        "reminder": today["reminder"] or "",
        "next_step": today["next_step"],
        "status": detail.get("status"),
        "status_kind": detail.get("status_kind"),
        "check_in": detail.get("check_in") or "",
        # The same words the page shows, never an empty string: a repaint can then never
        # blank a row it does not have a value for.
        "break_taken": detail.get("break_text") or "—",
        "check_out": detail.get("check_out") or "Not yet",
        "net": detail.get("net") or "0h 00m",
    })


@require_POST
def api_verify(request):
    data = _json_body(request)
    frames = _burst_frames(data)
    if frames is None:
        return JsonResponse({"match": False, "reason": "bad_image"}, status=400)

    # The whole burst goes to the face-service. It matches on the sharpest frame and its
    # neighbours and keeps the best score, so a burst whose middle frame caught a moving
    # head still matches the person standing in front of the camera.
    try:
        result = face_client.verify(frames)
    except face_client.FaceServiceError as exc:
        log.warning("face-service error on verify: %s", exc)
        audit("verify_error", request, detail=exc)
        return JsonResponse({"match": False, "reason": "face_service_down"}, status=502)

    if result.get("match"):
        employee_id = result.get("employee_id")
        score = _score_of(result)
        if not settings.LIVENESS_ENABLED:
            # Liveness is switched off: the matched face opens the punch panel. Nothing is
            # recorded until the person picks a punch and taps it.
            return _identity_response(request, employee_id, score)
        # The face is known. A printed photo and a phone screen show a still face, so the
        # scan only counts once a burst shows the head turning the way this page asked.
        # The direction is drawn here, at random, and travels inside the token so the
        # browser cannot pick the one it happens to have on video.
        direction = secrets.choice(("left", "right"))
        audit("verify_turn_asked", request, detail=f"{employee_id} {direction}")
        return JsonResponse({
            "match": False,
            "reason": "turn_needed",
            "name": result.get("name"),
            "token": _live_token(employee_id, score, direction),
            "direction": direction,
            "message": TURN_WORDS[direction],
        })

    # no_face, no_employees (nobody enrolled yet) or a below-threshold score.
    reason = result.get("reason") or "no_match"
    audit("verify_no_match", request, detail=f"score={result.get('score')} reason={reason}")
    return JsonResponse({"match": False, "reason": reason, "score": result.get("score")})


@require_POST
def api_turn(request):
    """Judge one burst for the head turn the page asked for.

    Nothing is written here: a turn only earns the right to call /api/record, and the
    token it returns is the only thing /api/record accepts.
    """
    data = _json_body(request)
    employee_id, score, direction = _read_live_token((data or {}).get("token"))
    if employee_id is None:
        return JsonResponse({
            "turn": False,
            "reason": "expired",
            "message": "That check took too long. Try again.",
        }, status=400)
    frames = _burst_frames(data)
    if frames is None:
        return JsonResponse({"turn": False, "reason": "bad_image"}, status=400)
    try:
        report = face_client.turn(frames, direction, _gap_ms(data))
    except face_client.FaceServiceError as exc:
        log.warning("face-service error on turn: %s", exc)
        audit("turn_error", request, detail=exc)
        return JsonResponse({"turn": False, "reason": "face_service_down"}, status=502)
    note = _turn_note(report)
    if not report.get("turn"):
        audit("turn_refused", request,
              detail=f"{employee_id} {report.get('reason')} {note}".strip())
        return JsonResponse({
            "turn": False,
            "reason": report.get("reason") or "not_turned",
            "direction": direction,
            "seen": report.get("seen"),
            "best_turn": report.get("best_turn"),
            "needed": report.get("needed"),
            "other_way": report.get("other_way"),
            "frames": report.get("frames"),
            "distinct": report.get("distinct"),
            "frame_ms": report.get("frame_ms"),
            "note": note,
            "message": (note or TURN_WORDS[direction]),
        })
    audit("turn_ok", request, detail=f"{employee_id} {direction}")
    employee = Employee.objects.filter(
        id=employee_id, active=True, deleted_at__isnull=True
    ).first()
    return JsonResponse({
        "turn": True,
        "direction": direction,
        "seen": report.get("seen"),
        "best_turn": report.get("best_turn"),
        "needed": report.get("needed"),
        "name": employee.name if employee else "",
        "token": _pass_token(employee_id, score),
        "panel": punch_panel(employee) if employee else None,
    })


@require_POST
def api_panel(request):
    """The punch panel for the face this token belongs to, after a punch or on demand."""
    data = _json_body(request)
    raw_token = (data or {}).get("token")
    if not raw_token:
        # No scan happened at all. Never tell the person a check took too long.
        return JsonResponse({"reason": "no_scan",
                             "message": "Look at the camera to confirm it is you."}, status=400)
    employee_id, score = _read_pass_token(raw_token)
    if employee_id is None:
        return JsonResponse({"reason": "expired",
                             "message": "That check took too long. Try again."}, status=400)
    employee = Employee.objects.filter(
        id=employee_id, active=True, deleted_at__isnull=True
    ).first()
    if employee is None:
        return JsonResponse({"reason": "inactive"}, status=403)
    return JsonResponse({
        "ok": True,
        "token": _pass_token(employee_id, score),
        "panel": punch_panel(employee),
    })


@require_POST
def api_punch(request):
    """Record the punch the person chose.

    The token proves the face that was just matched. `kind` is the punch they picked, and
    `confirm` says they answered the question the server asked about it.
    """
    data = _json_body(request)
    raw_token = (data or {}).get("token")
    if not raw_token:
        # No scan happened at all. Never tell the person a check took too long.
        return JsonResponse({"reason": "no_scan",
                             "message": "Look at the camera to confirm it is you."}, status=400)
    employee_id, score = _read_pass_token(raw_token)
    if employee_id is None:
        return JsonResponse({"reason": "expired",
                             "message": "That check took too long. Try again."}, status=400)
    kind = (data or {}).get("kind")
    confirm = bool((data or {}).get("confirm"))
    source = (AttendanceRecord.SOURCE_ME if current_employee(request) is not None
              else AttendanceRecord.SOURCE_KIOSK)
    record, status, extra = record_punch(employee_id, kind, score, source=source, confirm=confirm)
    employee = Employee.objects.filter(id=employee_id).first()
    if status is None:
        audit("punch", request, employee=employee,
              detail=f"{record.kind} {timezone.localtime(record.recorded_at):%H:%M}")
        receipt = punch_receipt(record)
        return JsonResponse({
            "ok": True,
            "receipt": receipt,
            # The same facts at the top level: the receipt card and anything else that
            # reads a punch do not have to dig for them.
            "kind": receipt["kind"],
            "time": receipt["time"],
            "employee_id": record.employee_id,
            "name": record.employee.name,
            "late": receipt["late"],
            "late_minutes": receipt["late_minutes"],
            "undo_token": _undo_token(record),
            "panel": punch_panel(record.employee),
        })
    if status == "confirm":
        return JsonResponse({
            "ok": False,
            "confirm": True,
            "kind": kind,
            "guard": extra.get("guard") or {},
        })
    if status == "too_early":
        audit("punch_too_early", request, employee=employee, detail=kind or "")
        return JsonResponse({
            "ok": False,
            "reason": "too_early",
            "name": employee.name if employee else "",
            "shift_start": extra.get("shift_start", ""),
            "earliest": extra.get("earliest", ""),
            "message": extra.get("message", "Check-in is not open yet."),
        })
    if status == "rest_day":
        audit("punch_rest_day", request, employee=employee, detail=kind or "")
        return JsonResponse({
            "ok": False,
            "reason": "rest_day",
            "name": employee.name if employee else "",
            "message": "Today is a rest day, so nothing was recorded.",
        })
    if status == "inactive":
        return JsonResponse({"ok": False, "reason": "inactive",
                             "message": "That account is disabled, so nothing was recorded."})
    if status == "unknown_kind":
        return JsonResponse({"ok": False, "reason": "unknown_kind",
                             "message": "That punch is not one we know."}, status=400)
    audit("punch_refused", request, employee=employee, detail=f"{kind} {extra.get('message', '')}")
    return JsonResponse({
        "ok": False,
        "reason": "not_now",
        "name": employee.name if employee else "",
        "message": extra.get("message", "That punch cannot be recorded now."),
        "panel": punch_panel(employee) if employee else None,
    })


@require_POST
def api_punch_undo(request):
    """Take back the punch the receipt is still offering to undo."""
    data = _json_body(request)
    record_id, employee_id = _read_undo_token((data or {}).get("token"))
    if record_id is None:
        return JsonResponse({"ok": False, "reason": "expired",
                             "message": "The undo window has closed. Press Fix on the punch instead."},
                            status=400)
    record, status = undo_punch(employee_id, record_id)
    employee = Employee.objects.filter(id=employee_id).first()
    if status == "expired":
        return JsonResponse({"ok": False, "reason": "expired",
                             "message": "The undo window has closed. Press Fix on the punch instead."},
                            status=400)
    if status is not None:
        return JsonResponse({"ok": False, "reason": status,
                             "message": "That punch cannot be taken back."}, status=400)
    audit("punch_undo", request, employee=employee, detail=str(record_id))
    return JsonResponse({
        "ok": True,
        "panel": punch_panel(record.employee),
        "message": "That punch was taken back. Nothing was recorded.",
    })


@require_POST
@employee_api
def api_me_early_leave(request):
    """The employee asks the owner to leave early today. Nothing is recorded by asking."""
    employee = current_employee(request)
    data = _json_body(request)
    fix, problem = request_early_leave(employee, (data or {}).get("leave_at"),
                                 (data or {}).get("reason"), (data or {}).get("note", ""))
    if problem:
        return JsonResponse({"ok": False, "message": problem}, status=400)
    audit("early_leave_asked", request, employee=employee,
          detail=f"{fix.leave_at:%H:%M} {fix.reason}")
    return JsonResponse({
        "ok": True,
        "message": "Asked. The owner has not answered yet.",
        "guide": day_guide(employee),
    })


@require_POST
@employee_api
def api_me_fix(request):
    """The employee asks the owner to correct one of their punches."""
    employee = current_employee(request)
    data = _json_body(request)
    fix, problem = request_fix(employee, (data or {}).get("punch_id"),
                               (data or {}).get("reason"), (data or {}).get("note", ""))
    if problem:
        return JsonResponse({"ok": False, "message": problem}, status=400)
    audit("fix_requested", request, employee=employee,
          detail=f"{fix.punch_id} {fix.reason}")
    return JsonResponse({"ok": True, "fix_id": fix.id,
                         "message": "Sent to the owner. The punch stays as it is until they answer."})


@require_GET
@admin_api
def api_fix_requests(request):
    return JsonResponse({"ok": True, "requests": fix_request_rows(pending_only=True),
                         "decided": fix_request_rows(answered_only=True)[:12]})


@require_POST
@admin_api
def api_fix_decide(request, fix_id):
    data = _json_body(request)
    approve = bool((data or {}).get("approve"))
    fixed_kind = (data or {}).get("kind") or ""
    fixed_time = None
    raw_time = (data or {}).get("time")
    if isinstance(raw_time, str) and raw_time:
        try:
            fixed_time = dt.datetime.strptime(raw_time, "%H:%M").time()
        except ValueError:
            return JsonResponse({"ok": False, "message": "That time is not HH:MM."}, status=400)
    fix, problem = decide_fix(fix_id, approve, settings.ADMIN_USERNAME, fixed_kind, fixed_time)
    if problem:
        return JsonResponse({"ok": False, "message": problem}, status=400)
    audit("fix_approved" if approve else "fix_rejected", request, employee=fix.employee,
          detail=f"{fix.id} {fix.reason}")
    return JsonResponse({"ok": True, "requests": fix_request_rows(pending_only=True),
                         "message": ("The correction was written and the original punch is kept."
                                     if approve else "The request was rejected.")})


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
        saved = face_client.enroll(employee.id, name, data["image_b64"])
    except face_client.FaceServiceError as exc:
        employee.delete()
        audit("enroll_failed", request, detail=f"{name}: {exc}")
        if exc.status == 422:
            return JsonResponse({"error": "bad_photo", "message": _enroll_message(exc)}, status=422)
        return JsonResponse({"error": "face_service_unavailable"}, status=502)
    employee.photo = _photo_value(saved, data["image_b64"])
    employee.save(update_fields=["photo"])
    audit("enroll", request, employee=employee, detail=name)
    return JsonResponse({
        "ok": True,
        "employee_id": employee.id,
        "name": name,
        "username": employee.username,
        "password": password,
    })


@require_GET
@admin_api
def api_employee_photo(request, employee_id):
    """The face stored for one employee, for the owner to look at."""
    employee = Employee.objects.filter(id=employee_id).first()
    if employee is None or not employee.photo:
        raise Http404("no photo")
    raw = employee.photo.split(",", 1)[-1]
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise Http404("no photo")
    response = HttpResponse(data, content_type="image/jpeg")
    response["Cache-Control"] = "no-store"
    return response


@require_POST
@admin_api
def api_employee_enroll(request, employee_id):
    """Take a new photo for an employee, without deleting the person.

    A bad enrolment photo is the other half of a face that is refused at the door, so
    replacing it has to be easy and has to leave the person's history alone.
    """
    employee = Employee.objects.filter(id=employee_id, deleted_at__isnull=True).first()
    if employee is None:
        return JsonResponse(
            {"error": "not_found", "message": "That employee is not on the list."}, status=404
        )
    data = _json_body(request)
    if not _valid_image(data):
        return JsonResponse(
            {"error": "image_required", "message": "A photo is required."}, status=400
        )
    try:
        saved = face_client.enroll(employee.id, employee.name, data["image_b64"])
    except face_client.FaceServiceError as exc:
        audit("enroll_failed", request, employee=employee, detail=f"re-enrol: {exc}")
        if exc.status == 422:
            return JsonResponse({"error": "bad_photo", "message": _enroll_message(exc)}, status=422)
        return JsonResponse({
            "error": "face_service_unavailable",
            "message": "The face service is not answering. Try again in a moment.",
        }, status=502)
    employee.photo = _photo_value(saved, data["image_b64"])
    employee.save(update_fields=["photo"])
    audit("enroll", request, employee=employee, detail="re-enrol")
    return JsonResponse({"ok": True, "photo_url": f"/api/employees/{employee.id}/photo"})


@require_POST
@admin_api
def api_employee_photo_remove(request, employee_id):
    """Take the stored face away without deleting the person.

    His face can be on more than one row; with two stored faces the highest score wins,
    so the wrong row can answer a scan. This clears the one that should not answer.
    """
    employee = Employee.objects.filter(id=employee_id, deleted_at__isnull=True).first()
    if employee is None:
        return JsonResponse(
            {"error": "not_found", "message": "That employee is not on the list."}, status=404
        )
    remove_photo(employee)
    audit("photo_removed", request, employee=employee, detail=employee.name)
    return JsonResponse({
        "ok": True,
        "has_photo": False,
        "message": (
            f"The stored face for {employee.name} was removed. "
            "They cannot check in until you save a new photo."
        ),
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
