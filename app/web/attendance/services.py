import datetime as dt

from django.conf import settings
from django.db import transaction
from django.utils import timezone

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


def day_summary(day=None):
    """Everything the dashboard needs for one local day, ready to serialise as JSON."""
    day = day or timezone.localdate()
    start, end = day_bounds(day)
    records = list(
        AttendanceRecord.objects.filter(recorded_at__gte=start, recorded_at__lt=end)
        .select_related("employee")
        .order_by("recorded_at")
    )
    employees = list(Employee.objects.order_by("name"))

    def fmt(ts):
        return timezone.localtime(ts).strftime("%H:%M")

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
        rows.append({
            "employee_id": emp.id,
            "name": emp.name,
            "initials": _initials(emp.name),
            "hue": _hue(emp.name),
            "active": emp.active,
            "first_check_in": fmt(first_in.recorded_at) if first_in else None,
            "last_event": last.kind if last else None,
            "last_time": fmt(last.recorded_at) if last else None,
            "records": len(recs),
            "inside": bool(last and last.kind == AttendanceRecord.CHECK_IN),
            "late": bool(first_in and first_in.is_late),
            "events": [{"kind": r.kind, "time": fmt(r.recorded_at)} for r in recs],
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
    today = timezone.localdate()
    return {
        "date": day.isoformat(),
        "date_label": date_label(day),
        "is_today": day == today,
        "work_start": settings.WORK_START,
        "grace_minutes": settings.LATE_GRACE_MINUTES,
        "totals": {
            "employees": sum(1 for r in rows if r["active"]),
            "present": sum(1 for r in rows if r["active"] and r["records"] > 0),
            "inside": len(in_now),
            "late": len(late),
            "absent": len(absent),
        },
        "in_now": in_now,
        "late": late,
        "absent": absent,
        "per_employee": rows,
    }
