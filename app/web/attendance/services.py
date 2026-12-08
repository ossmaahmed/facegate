import datetime as dt

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from . import face_client
from .models import AttendanceRecord, AuditLog, Employee

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def audit(action, request=None, employee=None, detail=""):
    ip = ""
    if request is not None:
        fwd = request.META.get("HTTP_X_FORWARDED_FOR", "")
        ip = (fwd.split(",")[0].strip() if fwd else request.META.get("REMOTE_ADDR", ""))[:64]
    AuditLog.objects.create(action=action, employee=employee, detail=str(detail)[:500], ip=ip)


def day_bounds(day=None):
    """Start and end of a local calendar day, as aware datetimes."""
    day = day or timezone.localdate()
    start = timezone.make_aware(dt.datetime.combine(day, dt.time.min))
    end = timezone.make_aware(dt.datetime.combine(day + dt.timedelta(days=1), dt.time.min))
    return start, end


def date_label(day):
    return f"{WEEKDAYS[day.weekday()]}, {day.day} {MONTHS[day.month - 1]} {day.year}"


def _late_cutoff(local_now):
    hh, mm = (int(x) for x in settings.WORK_START.split(":"))
    cutoff = local_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return cutoff + dt.timedelta(minutes=settings.LATE_GRACE_MINUTES)


def record_attendance(employee_id, score):
    """Record a scan. Returns (record, status) where status is None or "duplicate".

    Returns (None, "inactive") when the employee is missing or deactivated. The first
    scan of the day is a check-in and the next a check-out, but a scan inside the
    cooldown window returns the previous record instead of flipping the state.
    """
    now = timezone.now()
    start, end = day_bounds(timezone.localtime(now).date())
    with transaction.atomic():
        employee = Employee.objects.select_for_update().filter(id=employee_id).first()
        if employee is None or not employee.active:
            return None, "inactive"
        today = AttendanceRecord.objects.filter(
            employee=employee, recorded_at__gte=start, recorded_at__lt=end
        ).order_by("recorded_at")
        last = today.last()
        if last is not None:
            age = (now - last.recorded_at).total_seconds()
            if age < settings.ATTENDANCE_COOLDOWN_SECONDS:
                return last, "duplicate"
        count = today.count()
        kind = AttendanceRecord.CHECK_IN if count % 2 == 0 else AttendanceRecord.CHECK_OUT
        local_now = timezone.localtime(now)
        late = kind == AttendanceRecord.CHECK_IN and count == 0 and local_now > _late_cutoff(local_now)
        record = AttendanceRecord.objects.create(
            employee=employee, kind=kind, recorded_at=now, score=score, is_late=late
        )
    return record, None


def _initials(name):
    parts = [p for p in name.split() if p]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def _hue(name):
    return sum(ord(c) for c in name) * 37 % 360


def _fmt(ts):
    return timezone.localtime(ts).strftime("%H:%M")


def _duration(seconds):
    minutes = max(0, int(round(seconds / 60.0)))
    hours, rest = divmod(minutes, 60)
    return f"{hours}h {rest:02d}m"


def _worked(recs, now, live):
    """Time between each check-in and the check-out that follows it.

    A day with no break scan keeps the whole span, so a skipped break is never
    deducted from the hours. Returns (seconds, still_open); on a past day an open
    check-in counts only up to its last completed interval.
    """
    total = 0.0
    started = None
    for record in recs:
        if record.kind == AttendanceRecord.CHECK_IN:
            if started is None:
                started = record.recorded_at
        elif started is not None:
            total += (record.recorded_at - started).total_seconds()
            started = None
    if started is not None and live:
        total += (now - started).total_seconds()
    return total, started is not None


def employee_rows():
    """Every employee, active first, with what the dashboard list needs."""
    return [
        {"id": emp.id, "name": emp.name, "initials": _initials(emp.name), "active": emp.active}
        for emp in Employee.objects.order_by("-active", "name")
    ]


def system_status(records):
    """The checks the dashboard shows, each one measured right now."""
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
        database = True
    except Exception:  # the panel reports it, it does not raise
        database = False
    return {
        "database": database,
        "face": face_client.health(),
        "scans": len(records),
        "last_scan": _fmt(records[-1].recorded_at) if records else None,
    }


def _activity(records, day):
    """Scans and account changes for the day, newest first."""
    items = []
    for record in records:
        items.append({
            "sort": record.recorded_at.isoformat(),
            "time": _fmt(record.recorded_at),
            "name": record.employee.name,
            "action": "checked in" if record.kind == AttendanceRecord.CHECK_IN else "checked out",
            "tone": "ok" if record.kind == AttendanceRecord.CHECK_IN else "plain",
        })
    labels = {
        "enroll": ("added", "brand"),
        "activate": ("enabled", "brand"),
        "deactivate": ("disabled", "warn"),
    }
    start, end = day_bounds(day)
    entries = AuditLog.objects.filter(
        at__gte=start, at__lt=end, action__in=list(labels)
    ).select_related("employee").order_by("-at")[:20]
    for entry in entries:
        action, tone = labels[entry.action]
        name = entry.employee.name if entry.employee_id else (entry.detail or "Employee")
        items.append({
            "sort": entry.at.isoformat(),
            "time": _fmt(entry.at),
            "name": name,
            "action": action,
            "tone": tone,
        })
    items.sort(key=lambda item: item["sort"], reverse=True)
    return items[:8]


def day_summary(day=None):
    """Everything the dashboard needs for one local day, ready to serialise as JSON."""
    day = day or timezone.localdate()
    start, end = day_bounds(day)
    now = timezone.now()
    live = day == timezone.localdate()
    records = list(
        AttendanceRecord.objects.filter(recorded_at__gte=start, recorded_at__lt=end)
        .select_related("employee")
        .order_by("recorded_at")
    )
    employees = list(Employee.objects.order_by("name"))

    by_emp = {}
    for record in records:
        by_emp.setdefault(record.employee_id, []).append(record)

    rows = []
    for emp in employees:
        recs = by_emp.get(emp.id, [])
        if not recs and not emp.active:
            continue  # deactivated with nothing today: not worth a row
        first_in = recs[0] if recs else None
        last = recs[-1] if recs else None
        # With two scan kinds a day reads in/out/in/out: the first out-to-in gap is
        # the break, and a check-out is the last scan of the day when that is an out.
        break_start = break_end = None
        if len(recs) >= 3 and recs[1].kind == AttendanceRecord.CHECK_OUT and recs[2].kind == AttendanceRecord.CHECK_IN:
            break_start, break_end = recs[1], recs[2]
        check_out = last if last is not None and last.kind == AttendanceRecord.CHECK_OUT else None
        worked, still_open = _worked(recs, now, live)
        late_minutes = 0
        if first_in is not None and first_in.is_late:
            cutoff = _late_cutoff(timezone.localtime(first_in.recorded_at))
            late_minutes = max(1, int(round((first_in.recorded_at - cutoff).total_seconds() / 60)))
        rows.append({
            "employee_id": emp.id,
            "name": emp.name,
            "initials": _initials(emp.name),
            "hue": _hue(emp.name),
            "active": emp.active,
            "first_check_in": _fmt(first_in.recorded_at) if first_in else None,
            "check_in": _fmt(first_in.recorded_at) if first_in else None,
            "break_start": _fmt(break_start.recorded_at) if break_start else None,
            "break_end": _fmt(break_end.recorded_at) if break_end else None,
            "break_label": (
                f"{_fmt(break_start.recorded_at)} - {_fmt(break_end.recorded_at)}"
                if break_start and break_end else None
            ),
            "check_out": _fmt(check_out.recorded_at) if check_out else None,
            "net": _duration(worked) if recs else None,
            "net_seconds": int(worked),
            "net_open": still_open,
            "last_event": last.kind if last else None,
            "last_time": _fmt(last.recorded_at) if last else None,
            "records": len(recs),
            "inside": bool(last and last.kind == AttendanceRecord.CHECK_IN),
            "late": bool(first_in and first_in.is_late),
            "late_minutes": late_minutes,
            "events": [{"kind": r.kind, "time": _fmt(r.recorded_at)} for r in recs],
        })

    rows.sort(key=lambda r: (not (r["inside"] and r["active"]), r["name"].lower()))
    in_now = [
        {"employee_id": r["employee_id"], "name": r["name"], "initials": r["initials"],
         "hue": r["hue"], "since": r["last_time"]}
        for r in rows if r["inside"] and r["active"]
    ]
    late = [
        {"employee_id": r["employee_id"], "name": r["name"], "initials": r["initials"],
         "hue": r["hue"], "arrived": r["first_check_in"]}
        for r in rows if r["late"]
    ]
    absent = [
        {"employee_id": r["employee_id"], "name": r["name"], "initials": r["initials"],
         "hue": r["hue"]}
        for r in rows if r["active"] and r["records"] == 0
    ]
    return {
        "date": day.isoformat(),
        "date_label": date_label(day),
        "is_today": day == timezone.localdate(),
        "work_start": settings.WORK_START,
        "grace_minutes": settings.LATE_GRACE_MINUTES,
        "totals": {
            # Counted over every employee: a disabled person with no scans today has
            # no row in the day log but is still part of the headcount.
            "employees": sum(1 for e in employees if e.active),
            "disabled": sum(1 for e in employees if not e.active),
            "present": sum(1 for r in rows if r["active"] and r["records"] > 0),
            "inside": len(in_now),
            "late": len(late),
            "absent": len(absent),
        },
        "in_now": in_now,
        "late": late,
        "absent": absent,
        "per_employee": rows,
        "activity": _activity(records, day),
        "status": system_status(records),
    }
