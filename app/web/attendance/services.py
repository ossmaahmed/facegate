import datetime as dt

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import AttendanceRecord, AuditLog, Employee


def audit(action, request=None, employee=None, detail=""):
    ip = ""
    if request is not None:
        fwd = request.META.get("HTTP_X_FORWARDED_FOR", "")
        ip = (fwd.split(",")[0].strip() if fwd else request.META.get("REMOTE_ADDR", ""))[:64]
    AuditLog.objects.create(action=action, employee=employee, detail=str(detail)[:500], ip=ip)


def today_bounds(now=None):
    now = timezone.localtime(now or timezone.now())
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + dt.timedelta(days=1)


def _late_cutoff(local_now):
    hh, mm = (int(x) for x in settings.WORK_START.split(":"))
    cutoff = local_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return cutoff + dt.timedelta(minutes=settings.LATE_GRACE_MINUTES)


def record_attendance(employee_id, score):
    """First verification of the local day is a check-in, the next a check-out, and so on."""
    now = timezone.now()
    start, end = today_bounds(now)
    with transaction.atomic():
        employee = Employee.objects.select_for_update().filter(id=employee_id, active=True).first()
        if employee is None:
            return None
        count = AttendanceRecord.objects.filter(
            employee=employee, recorded_at__gte=start, recorded_at__lt=end
        ).count()
        kind = AttendanceRecord.CHECK_IN if count % 2 == 0 else AttendanceRecord.CHECK_OUT
        late = kind == AttendanceRecord.CHECK_IN and count == 0 and timezone.localtime(now) > _late_cutoff(timezone.localtime(now))
        record = AttendanceRecord.objects.create(
            employee=employee, kind=kind, recorded_at=now, score=score, is_late=late
        )
    return record


def today_summary():
    start, end = today_bounds()
    records = list(
        AttendanceRecord.objects.filter(recorded_at__gte=start, recorded_at__lt=end)
        .select_related("employee")
        .order_by("recorded_at")
    )
    by_emp = {}
    for r in records:
        by_emp.setdefault(r.employee_id, []).append(r)

    def fmt(ts):
        return timezone.localtime(ts).strftime("%H:%M")

    per_employee, in_now, late = [], [], []
    for emp_id, recs in by_emp.items():
        emp = recs[0].employee
        first_in = recs[0]
        last = recs[-1]
        inside = last.kind == AttendanceRecord.CHECK_IN
        row = {
            "employee_id": emp_id,
            "name": emp.name,
            "first_check_in": fmt(first_in.recorded_at),
            "last_event": last.kind,
            "last_time": fmt(last.recorded_at),
            "records": len(recs),
            "inside": inside,
            "late": first_in.is_late,
            "events": [{"kind": r.kind, "time": fmt(r.recorded_at)} for r in recs],
        }
        per_employee.append(row)
        if inside:
            in_now.append({"employee_id": emp_id, "name": emp.name, "since": fmt(last.recorded_at)})
        if first_in.is_late:
            late.append({"employee_id": emp_id, "name": emp.name, "arrived": fmt(first_in.recorded_at)})
    per_employee.sort(key=lambda r: r["name"].lower())
    return {
        "date": timezone.localtime().strftime("%Y-%m-%d"),
        "in_now": in_now,
        "late": late,
        "per_employee": per_employee,
    }
