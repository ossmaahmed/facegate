import datetime as dt
import re
import secrets

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from . import face_client
from .models import AttendanceRecord, AuditLog, Employee, LeaveRequest, Schedule

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]
SHORT_WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
SHORT_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

# No 0/O or 1/l/I: these get read out loud and typed by hand.
PASSWORD_ALPHABET = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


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


def short_date_label(day):
    return f"{SHORT_WEEKDAYS[day.weekday()]} {day.day} {SHORT_MONTHS[day.month - 1]}"


def _fmt(ts):
    return timezone.localtime(ts).strftime("%H:%M")


def _fmt_time(value):
    return value.strftime("%H:%M") if value else ""


def _duration(seconds):
    # Whole minutes, rounded down: a day is shown as it was to the minute and never
    # credited with seconds nobody worked.
    minutes = max(0, int(seconds // 60))
    hours, rest = divmod(minutes, 60)
    return f"{hours}h {rest:02d}m"


def _initials(name):
    parts = [p for p in name.split() if p]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def _hue(name):
    return sum(ord(c) for c in name) * 37 % 360


# ---------- the weekly schedule ----------

def schedule_rows():
    return list(Schedule.objects.order_by("weekday"))


def schedule_for_day(day):
    """The schedule row that applies to a local date."""
    return Schedule.objects.filter(weekday=day.weekday()).first()


def schedule_payload(day=None):
    """The hours in force on a day, for headers and for the snapshot on a record."""
    day = day or timezone.localdate()
    row = schedule_for_day(day)
    if row is None:
        # Nothing configured yet: fall back to the environment defaults.
        start = _parse_setting_time(settings.WORK_START, dt.time(9, 0))
        return {
            "weekday": day.weekday(),
            "working_day": True,
            "shift_start": start,
            "shift_end": (dt.datetime.combine(day, start) + dt.timedelta(hours=8)).time(),
            # A sensible break, not an empty one: a fresh install should come up with a
            # real lunch hour rather than a shift nobody can take a break in.
            "break_start": dt.time(13, 0),
            "break_end": dt.time(14, 0),
            "grace_minutes": int(settings.LATE_GRACE_MINUTES or 0),
        }
    return {
        "weekday": row.weekday,
        "working_day": row.working_day,
        "shift_start": row.shift_start,
        "shift_end": row.shift_end,
        "break_start": row.break_start,
        "break_end": row.break_end,
        "grace_minutes": row.grace_minutes,
    }


def _parse_setting_time(value, fallback):
    try:
        hour, minute = (int(part) for part in str(value).split(":")[:2])
        return dt.time(hour, minute)
    except (TypeError, ValueError):
        return fallback


def shift_label(payload):
    """`09:00 - 17:00`, or `Rest day` when the day is off."""
    if not payload or not payload.get("working_day"):
        return "Rest day"
    if not payload.get("shift_start") or not payload.get("shift_end"):
        return "No shift set"
    return f"{_fmt_time(payload['shift_start'])} - {_fmt_time(payload['shift_end'])}"


def break_label(payload):
    if not payload or not payload.get("break_start") or not payload.get("break_end"):
        return None
    return f"{_fmt_time(payload['break_start'])} - {_fmt_time(payload['break_end'])}"


def measured_against(payload):
    """The line that says what a day was measured against."""
    bits = [shift_label(payload)]
    brk = break_label(payload)
    if brk:
        bits.append(f"break {brk}")
    grace = (payload or {}).get("grace_minutes") or 0
    bits.append(f"{grace} min grace" if grace else "no grace")
    return ", ".join(bits)


def save_schedule(rows, grace_minutes=None):
    """Write the seven weekday rows. Times arrive as HH:MM strings.

    Returns a list of human readable problems; an empty list means it was saved.
    """
    problems = []
    parsed = {}
    for row in rows or []:
        weekday = int(row.get("weekday", -1))
        if weekday not in range(7):
            problems.append("Unknown weekday in the schedule.")
            continue
        working = bool(row.get("working_day"))
        try:
            shift_start = _parse_posted_time(row.get("shift_start"), "shift start", WEEKDAYS[weekday], problems)
            shift_end = _parse_posted_time(row.get("shift_end"), "shift end", WEEKDAYS[weekday], problems)
        except ValueError:
            continue
        break_start = _parse_posted_time(row.get("break_start"), None, WEEKDAYS[weekday], problems)
        break_end = _parse_posted_time(row.get("break_end"), None, WEEKDAYS[weekday], problems)
        if shift_start and shift_end and shift_end <= shift_start:
            problems.append(f"{WEEKDAYS[weekday]}: the shift has to end after it starts.")
        if (break_start and not break_end) or (break_end and not break_start):
            problems.append(f"{WEEKDAYS[weekday]}: a break needs both a start and an end.")
        if break_start and break_end:
            if break_end <= break_start:
                problems.append(f"{WEEKDAYS[weekday]}: the break has to end after it starts.")
            elif shift_start and shift_end and (break_start < shift_start or break_end > shift_end):
                problems.append(f"{WEEKDAYS[weekday]}: the break has to sit inside the shift.")
        parsed[weekday] = {
            "working_day": working,
            "shift_start": shift_start,
            "shift_end": shift_end,
            "break_start": break_start,
            "break_end": break_end,
        }
    if problems:
        return problems

    with transaction.atomic():
        for weekday, values in parsed.items():
            row = Schedule.objects.filter(weekday=weekday).first() or Schedule(weekday=weekday)
            row.working_day = values["working_day"]
            row.shift_start = values["shift_start"]
            row.shift_end = values["shift_end"]
            row.break_start = values["break_start"]
            row.break_end = values["break_end"]
            if grace_minutes is not None:
                row.grace_minutes = grace_minutes
            row.save()
    return []


def _parse_posted_time(value, label, day_name, problems):
    value = (value or "").strip()
    if not value:
        return None
    try:
        hour, minute = (int(part) for part in value.split(":")[:2])
        return dt.time(hour, minute)
    except (TypeError, ValueError):
        if label:
            problems.append(f"{day_name}: {label} is not a time.")
        return None


# ---------- employee accounts ----------

def generate_password(groups=3, size=4):
    chunks = ["".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(size)) for _ in range(groups)]
    return "-".join(chunks)


def unique_username(name, exclude_id=None):
    base = re.sub(r"[^a-z0-9]+", ".", (name or "").strip().lower()).strip(".")[:40] or "employee"
    candidate = base
    suffix = 1
    while _username_taken(candidate, exclude_id):
        suffix += 1
        candidate = f"{base}{suffix}"
    return candidate


def _username_taken(candidate, exclude_id=None):
    """Sign-in ignores case, so two usernames that differ only in case are one name."""
    rows = Employee.objects.filter(username__iexact=candidate)
    if exclude_id is not None:
        rows = rows.exclude(id=exclude_id)
    return rows.exists()


def ensure_username(employee):
    """Give an employee a username if it has none, so a reset hands over both parts.

    Employees created before sign-in existed have no username, and a password alone
    can never sign in: the reset window would show an empty name next to a new
    password and the sign-in would keep failing.
    """
    if employee.username:
        return employee.username
    employee.username = unique_username(employee.name, exclude_id=employee.id)
    employee.save(update_fields=["username"])
    return employee.username


def create_employee(name):
    """Create the employee with a generated password. Returns (employee, password)."""
    password = generate_password()
    employee = Employee(name=name, username=unique_username(name))
    employee.set_password(password)
    employee.save()
    return employee, password


def reset_password(employee):
    ensure_username(employee)
    password = generate_password()
    employee.set_password(password)
    employee.save(update_fields=["password"])
    return password


def rename_employee(employee, name):
    """Change the name on the account. History follows it: records point at the row."""
    employee.name = name.strip()[:120]
    employee.save(update_fields=["name"])
    return employee


def delete_employee(employee):
    """Remove the account and its access; the attendance history stays.

    The sign-in is wiped and the stored face is dropped so the kiosk stops matching
    this person. The row itself is kept because the records reference it, and deleting
    them is not something this app ever does.
    """
    employee.deleted_at = timezone.now()
    employee.active = False
    employee.username = None
    employee.password = ""
    employee.embedding = None
    employee.save(update_fields=["deleted_at", "active", "username", "password", "embedding"])
    return employee


def employee_by_login(username, password):
    """The active employee whose username and password match, or None."""
    if not username or not password:
        return None
    employee = Employee.objects.filter(
        username__iexact=username.strip(), active=True, deleted_at__isnull=True
    ).first()
    if employee is None or not employee.check_password(password):
        return None
    return employee


def sign_in_problem(username, password):
    """Why an employee sign-in did not go through, in words the admin can act on.

    A single 'wrong username or password' hides the three cases an admin actually
    hits: the account is disabled, the password is not the one on screen, or the
    username is not one of ours. Staff usernames are not a secret in this app (the
    admin list shows them), so naming the case saves a reset loop.
    """
    lookup = (username or "").strip()
    if lookup and lookup.lower() != (settings.ADMIN_USERNAME or "").lower():
        match = Employee.objects.filter(username__iexact=lookup).first()
        if match is not None:
            if not match.active:
                return "That account is disabled. Ask your admin to enable it."
            return "That password does not match. Ask your admin for a new one."
        return "No employee has that username. Ask your admin for the one shown with the password."
    return "Wrong username or password."


# ---------- scanning ----------

def _in_break_window(local_time, payload):
    if not payload or not payload.get("break_start") or not payload.get("break_end"):
        return False
    return payload["break_start"] <= local_time.time() < payload["break_end"]


def earliest_check_in(payload):
    """The earliest clock time a check-in is accepted: shift start minus the allowance.

    Never earlier than midnight: a shift that starts just after midnight opens at 00:00
    rather than the evening before, so the allowance cannot cross into the previous day.
    """
    if not payload or not payload.get("shift_start"):
        return None
    midnight = dt.datetime.combine(dt.date(2000, 1, 1), dt.time.min)
    start = dt.datetime.combine(dt.date(2000, 1, 1), payload["shift_start"])
    return max(start - dt.timedelta(minutes=settings.CHECKIN_EARLY_MINUTES), midnight).time()


def _before_check_in(payload, local_now):
    """True while the clock is still short of the moment a check-in would be accepted.

    A day that has not opened yet is not an absence: at 07:00 with a 09:00 shift nobody
    is late and nobody has missed anything.
    """
    earliest = earliest_check_in(payload)
    if earliest is None:
        return False
    return local_now.time() < earliest


def classify_scan(last, local_now, payload, break_taken=False):
    """What this scan means, worked out on the server.

    Returns (kind, reason). kind is None when the scan is refused and reason says why:
    "too_early" before check-in opens, "done" after the day's check-out. Four scans make
    a day: check-in, break start, break end, check-out, and the break has to sit inside
    the configured break window and happens once.
    """
    if payload and payload.get("working_day") is False:
        # The admin defines the rest days, so a scan on one records nothing: there is no
        # shift to be early for, late for, or inside.
        return None, "rest_day"
    if last is None:
        earliest = earliest_check_in(payload)
        if payload and payload.get("working_day") and earliest is not None and local_now.time() < earliest:
            return None, "too_early"
        return AttendanceRecord.CHECK_IN, None
    if last.kind == AttendanceRecord.CHECK_OUT:
        return None, "done"
    if last.kind == AttendanceRecord.BREAK_START:
        # Ending a break is always accepted: a break that ran past the window is recorded
        # as it really was and flagged, never quietly capped.
        return AttendanceRecord.BREAK_END, None
    if last.kind == AttendanceRecord.BREAK_END:
        return AttendanceRecord.CHECK_OUT, None
    if not break_taken and _in_break_window(local_now, payload):
        return AttendanceRecord.BREAK_START, None
    # A second scan inside the window after the one break of the day is the check-out,
    # not another break.
    return AttendanceRecord.CHECK_OUT, None


def late_for(local_now, payload):
    """Minutes late against shift start plus grace, or 0 when on time."""
    if not payload or not payload.get("working_day") or not payload.get("shift_start"):
        return 0
    cutoff = dt.datetime.combine(local_now.date(), payload["shift_start"])
    cutoff += dt.timedelta(minutes=payload.get("grace_minutes") or 0)
    naive_now = local_now.replace(tzinfo=None)
    if naive_now <= cutoff:
        return 0
    # Whole minutes, rounded down like every other figure on the page; any lateness at
    # all still counts as at least a minute.
    return max(1, int((naive_now - cutoff).total_seconds() // 60))


def record_attendance(employee_id, score):
    """Record a scan. Returns (record, status).

    status is None, "duplicate", "inactive", "too_early", "rest_day" or "done". Nothing is
    written for the last five: a scan inside the cooldown keeps the previous record, a scan
    before check-in opens is refused, a scan on a day the admin set as a rest day is
    refused, and a scan after the day's check-out is refused.
    """
    now = timezone.now()
    local_now = timezone.localtime(now)
    start, end = day_bounds(local_now.date())
    payload = schedule_payload(local_now.date())
    with transaction.atomic():
        employee = Employee.objects.select_for_update().filter(id=employee_id).first()
        if employee is None or not employee.active or employee.deleted_at is not None:
            return None, "inactive"
        today = list(
            AttendanceRecord.objects.filter(
                employee=employee, recorded_at__gte=start, recorded_at__lt=end
            ).order_by("recorded_at")
        )
        last = today[-1] if today else None
        if last is not None:
            age = (now - last.recorded_at).total_seconds()
            if age < settings.ATTENDANCE_COOLDOWN_SECONDS:
                return last, "duplicate"
        kind, reason = classify_scan(
            last, local_now, payload,
            break_taken=any(r.kind == AttendanceRecord.BREAK_START for r in today),
        )
        if reason:
            return None, reason
        minutes = late_for(local_now, payload) if kind == AttendanceRecord.CHECK_IN else 0
        record = AttendanceRecord.objects.create(
            employee=employee,
            kind=kind,
            recorded_at=now,
            score=score,
            is_late=minutes > 0,
            late_minutes=minutes,
            shift_start=payload["shift_start"],
            shift_end=payload["shift_end"],
            break_start=payload["break_start"],
            break_end=payload["break_end"],
            grace_minutes=payload["grace_minutes"],
        )
    return record, None


def _aware(day, clock):
    """A local date and time as an aware datetime in the project's timezone."""
    return timezone.make_aware(dt.datetime.combine(day, clock))


def close_unfinished(day=None):
    """End what a day leaves open: a break past its window, and a check-out nobody made.

    There is no background worker in this app, so the tidying happens when a day is read.
    A break that was never ended is closed at the break window end and flagged. A missing
    check-out is only closed for the employee when the owner has turned
    AUTO_CLOSE_MISSING_CHECKOUT on, because closing someone's day is their decision.
    """
    day = day or timezone.localdate()
    if day > timezone.localdate():
        return 0
    start, end = day_bounds(day)
    now = timezone.now()
    changed = 0
    by_employee = {}
    for record in AttendanceRecord.objects.filter(
        recorded_at__gte=start, recorded_at__lt=end
    ).order_by("recorded_at"):
        by_employee.setdefault(record.employee_id, []).append(record)
    for employee_id, recs in by_employee.items():
        break_start, break_end = _break_range(recs)
        if break_start is not None and break_end is None and break_start.break_end:
            window_end = _aware(day, break_start.break_end)
            if now >= window_end:
                AttendanceRecord.objects.create(
                    employee_id=employee_id,
                    kind=AttendanceRecord.BREAK_END,
                    recorded_at=window_end,
                    score=0.0,
                    flag=AttendanceRecord.FLAG_BREAK_NOT_ENDED,
                    shift_start=break_start.shift_start,
                    shift_end=break_start.shift_end,
                    break_start=break_start.break_start,
                    break_end=break_start.break_end,
                    grace_minutes=break_start.grace_minutes,
                )
                changed += 1
                recs = list(AttendanceRecord.objects.filter(
                    employee_id=employee_id, recorded_at__gte=start, recorded_at__lt=end
                ).order_by("recorded_at"))
        first = recs[0]
        last = recs[-1]
        if settings.AUTO_CLOSE_MISSING_CHECKOUT and first.shift_end and last.kind in AttendanceRecord.INSIDE_KINDS:
            close_at = _aware(day, first.shift_end) + dt.timedelta(minutes=settings.AUTO_CLOSE_AFTER_MINUTES)
            if now >= close_at:
                AttendanceRecord.objects.create(
                    employee_id=employee_id,
                    kind=AttendanceRecord.CHECK_OUT,
                    recorded_at=close_at,
                    score=0.0,
                    flag=AttendanceRecord.FLAG_NO_CHECK_OUT,
                    flag_minutes=settings.AUTO_CLOSE_AFTER_MINUTES,
                    shift_start=first.shift_start,
                    shift_end=first.shift_end,
                    break_start=first.break_start,
                    break_end=first.break_end,
                    grace_minutes=first.grace_minutes,
                )
                changed += 1
    return changed


# ---------- reading a day back ----------

def _worked(recs, now, live):
    """Time on the premises: check-in to break start, break end to check-out.

    A day with no break scan keeps the whole span, so a skipped break is never
    deducted from the hours.
    """
    total = 0.0
    started = None
    for record in recs:
        if record.kind in AttendanceRecord.INSIDE_KINDS:
            if started is None:
                started = record.recorded_at
        elif started is not None:
            total += (record.recorded_at - started).total_seconds()
            started = None
    if started is not None and live:
        total += (now - started).total_seconds()
    return total, started is not None


def _after(start, end, shift_end):
    """Seconds of [start, end) that fall after the shift end of that day."""
    if shift_end is None:
        return 0.0
    boundary = timezone.make_aware(dt.datetime.combine(timezone.localtime(start).date(), shift_end))
    cut = max(start, boundary)
    return max(0.0, (end - cut).total_seconds())


def _shift_end_of(recs, shift_end=None):
    """The shift end a day was measured against: the snapshot wins over the schedule."""
    for record in recs:
        if record.shift_end:
            return record.shift_end
    return shift_end


def _overtime(recs, now, live, shift_end=None):
    """Seconds worked after the shift end, kept apart from the regular hours.

    The shift end comes from the snapshot on the records, so an old day keeps the
    overtime it was measured against after the schedule changes.
    """
    # The snapshot on the records wins over the schedule in force now: an old day keeps
    # the hours it was measured against.
    shift_end = _shift_end_of(recs, shift_end)
    if shift_end is None:
        return 0.0
    total = 0.0
    started = None
    for record in recs:
        if record.kind in AttendanceRecord.INSIDE_KINDS:
            if started is None:
                started = record.recorded_at
        elif started is not None:
            total += _after(started, record.recorded_at, shift_end)
            started = None
    if started is not None and live:
        total += _after(started, now, shift_end)
    return total


def _break_range(recs):
    """(break_start, break_end) records, plus whether the break is still open."""
    started = None
    ended = None
    for record in recs:
        if record.kind == AttendanceRecord.BREAK_START and started is None:
            started = record
        elif record.kind == AttendanceRecord.BREAK_END and started is not None and ended is None:
            ended = record
    return started, ended


def _day_facts(recs, now, live, shift_end=None):
    """The facts a day row shows, from its scans."""
    check_in = next((r for r in recs if r.kind == AttendanceRecord.CHECK_IN), None)
    check_out = next((r for r in reversed(recs) if r.kind == AttendanceRecord.CHECK_OUT), None)
    break_start, break_end = _break_range(recs)
    last = recs[-1] if recs else None
    worked, open_interval = _worked(recs, now, live)
    overtime = _overtime(recs, now, live, shift_end)
    if break_start is not None and break_end is None:
        break_text = f"{_fmt(break_start.recorded_at)} - now"
    elif break_start is not None and break_end is not None:
        break_text = f"{_fmt(break_start.recorded_at)} - {_fmt(break_end.recorded_at)}"
    else:
        break_text = None
    flags = []
    flag_minutes = 0
    for record in recs:
        if record.flag == AttendanceRecord.FLAG_BREAK_NOT_ENDED:
            flags.append("Break was never ended")
        elif record.flag == AttendanceRecord.FLAG_NO_CHECK_OUT:
            flags.append("No check-out")
    if break_start is not None and break_end is not None and break_start.break_start and break_start.break_end:
        window = (
            dt.datetime.combine(dt.date(2000, 1, 1), break_start.break_end)
            - dt.datetime.combine(dt.date(2000, 1, 1), break_start.break_start)
        ).total_seconds()
        over = int(((break_end.recorded_at - break_start.recorded_at).total_seconds() - window) // 60)
        if over > 0:
            flags.append(f"Break ran {over} min past the window")
            flag_minutes = over
    # A day that ran past its shift end with nobody checked out is flagged whether or not
    # the owner let the app close it for them.
    day_end = _shift_end_of(recs, shift_end)
    if check_in is not None and check_out is None and day_end is not None and "No check-out" not in flags:
        end_at = _aware(timezone.localtime(now).date(), day_end)
        if now >= end_at:
            flags.append("No check-out")
            if not flag_minutes:
                flag_minutes = int((now - end_at).total_seconds() // 60)
    return {
        "flag": " / ".join(flags) if flags else None,
        "flag_minutes": flag_minutes,
        "check_in": _fmt(check_in.recorded_at) if check_in else None,
        "check_out": _fmt(check_out.recorded_at) if check_out else None,
        "break_start": _fmt(break_start.recorded_at) if break_start else None,
        "break_end": _fmt(break_end.recorded_at) if break_end else None,
        "break_text": break_text,
        "net": _duration(worked) if recs else None,
        "net_seconds": int(worked),
        "net_open": open_interval,
        "on_break": bool(last is not None and last.kind == AttendanceRecord.BREAK_START),
        "inside": bool(last is not None and last.kind in AttendanceRecord.INSIDE_KINDS),
        "last_event": last.kind if last else None,
        "last_time": _fmt(last.recorded_at) if last else None,
        "records": len(recs),
        "late_minutes": max([r.late_minutes for r in recs] or [0]),
        "overtime_seconds": int(round(overtime)),
        "overtime": _duration(overtime) if overtime >= 60 else None,
    }


def employee_rows():
    """Every employee who still has an account, active first, with what the list needs."""
    return [
        {"id": emp.id, "name": emp.name, "initials": _initials(emp.name),
         "active": emp.active, "username": emp.username or "",
         "photo": bool(emp.photo)}
        for emp in Employee.objects.filter(deleted_at__isnull=True).order_by("-active", "name")
    ]


def remove_photo(employee):
    """Take the stored face away: no photo, no embedding.

    The camera matches on the embedding, so clearing it is what makes the person
    unmatchable until a new photo is saved; the photo goes with it, because the row
    must not show a face that is no longer in use.
    """
    Employee.objects.filter(id=employee.id).update(photo="", embedding=None)
    employee.photo = ""
    employee.embedding = None
    return employee


def archived_employees():
    """Employees whose account was removed, with what the archive list shows.

    Nothing here is purged: the row and every record it owns stay, so the archive can
    open any of them and read the old attendance.
    """
    rows = []
    for emp in Employee.objects.filter(deleted_at__isnull=False).order_by("-deleted_at", "name"):
        records = AttendanceRecord.objects.filter(employee=emp)
        days = {timezone.localtime(ts).date() for ts in records.values_list("recorded_at", flat=True)}
        rows.append({
            "id": emp.id,
            "name": emp.name,
            "initials": _initials(emp.name),
            "removed_on": timezone.localtime(emp.deleted_at).strftime("%d %b %Y"),
            "days": len(days),
            "records": records.count(),
        })
    return rows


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
    labels = {
        AttendanceRecord.CHECK_IN: ("checked in", "ok"),
        AttendanceRecord.BREAK_START: ("started break", "warn"),
        AttendanceRecord.BREAK_END: ("returned from break", "ok"),
        AttendanceRecord.CHECK_OUT: ("checked out", "plain"),
    }
    items = []
    for record in records:
        action, tone = labels.get(record.kind, ("scanned", "plain"))
        items.append({
            "sort": record.recorded_at.isoformat(),
            "time": _fmt(record.recorded_at),
            "name": record.employee.name,
            "action": action,
            "tone": tone,
        })
    audit_labels = {
        "enroll": ("added", "brand"),
        "activate": ("enabled", "brand"),
        "deactivate": ("disabled", "warn"),
        "password_reset": ("password reset", "warn"),
    }
    start, end = day_bounds(day)
    entries = AuditLog.objects.filter(
        at__gte=start, at__lt=end, action__in=list(audit_labels)
    ).select_related("employee").order_by("-at")[:20]
    for entry in entries:
        action, tone = audit_labels[entry.action]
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
    close_unfinished(day)
    start, end = day_bounds(day)
    now = timezone.now()
    live = day == timezone.localdate()
    payload = schedule_payload(day)
    records = list(
        AttendanceRecord.objects.filter(recorded_at__gte=start, recorded_at__lt=end)
        .select_related("employee")
        .order_by("recorded_at")
    )
    # A removed employee leaves the dashboard entirely; their days live in the archive.
    employees = list(Employee.objects.filter(deleted_at__isnull=True).order_by("name"))
    on_leave_ids = set(
        LeaveRequest.objects.filter(day=day, status=LeaveRequest.APPROVED)
        .values_list("employee_id", flat=True)
    )

    started = {emp.id: _started_on(emp) for emp in employees}
    # Today, before check-in opens, nobody has missed anything yet.
    before_check_in = live and _before_check_in(payload, timezone.localtime())

    by_emp = {}
    for record in records:
        by_emp.setdefault(record.employee_id, []).append(record)

    rows = []
    for emp in employees:
        recs = by_emp.get(emp.id, [])
        if not recs and (not emp.active or emp.deleted_at is not None):
            continue  # deactivated with nothing today: not worth a row
        facts = _day_facts(recs, now, live, payload.get("shift_end"))
        rows.append({
            "employee_id": emp.id,
            "name": emp.name,
            "initials": _initials(emp.name),
            "hue": _hue(emp.name),
            "active": emp.active,
            "first_check_in": facts["check_in"],
            "rest_day": not payload["working_day"],
            "on_leave": emp.id in on_leave_ids and not recs,
            "not_started": (not recs and started.get(emp.id) is not None
                            and day < started[emp.id]),
            "waiting": bool(not recs and before_check_in and emp.active),
            "events": [{"kind": r.kind, "time": _fmt(r.recorded_at)} for r in recs],
            **facts,
        })

    rows.sort(key=lambda r: (not ((r["inside"] or r["on_break"]) and r["active"]), r["name"].lower()))
    on_site = [
        {"employee_id": r["employee_id"], "name": r["name"], "initials": r["initials"],
         "hue": r["hue"], "since": r["last_time"], "on_break": r["on_break"]}
        for r in rows if (r["inside"] or r["on_break"]) and r["active"]
    ]
    late = [
        {"employee_id": r["employee_id"], "name": r["name"], "initials": r["initials"],
         "hue": r["hue"], "arrived": r["check_in"], "minutes": r["late_minutes"]}
        for r in rows if r["late_minutes"] > 0
    ]
    absent = [] if not payload["working_day"] else [
        {"employee_id": r["employee_id"], "name": r["name"], "initials": r["initials"],
         "hue": r["hue"]}
        for r in rows if r["active"] and r["records"] == 0 and not r["on_leave"]
        and not r["not_started"] and not r["waiting"]
    ]
    pending_leave = LeaveRequest.objects.filter(status=LeaveRequest.PENDING).count()
    notifications = []
    for item in late:
        notifications.append({
            "tone": "warn",
            "title": f"{item['name']} arrived late",
            "detail": f"{item['minutes']} min after {_fmt_time(payload['shift_start'])}"
                      f" and {payload['grace_minutes']} min grace",
            "time": item["arrived"] or "",
        })
    for item in absent:
        notifications.append({
            "tone": "danger",
            "title": (f"{item['name']} has not arrived" if live else f"{item['name']} did not arrive"),
            "detail": "No scan on this day",
            "time": "",
        })
    if pending_leave:
        notifications.append({
            "tone": "brand",
            "title": f"{pending_leave} leave request{'s' if pending_leave != 1 else ''} waiting",
            "detail": "Approve or reject below",
            "time": "",
        })
    return {
        "date": day.isoformat(),
        "date_label": date_label(day),
        "short_date": short_date_label(day),
        "is_today": day == timezone.localdate(),
        "work_start": _fmt_time(payload["shift_start"]),
        "grace_minutes": payload["grace_minutes"],
        "schedule": {
            "working_day": payload["working_day"],
            "shift": shift_label(payload),
            "break": break_label(payload),
        },
        "totals": {
            # Counted over every employee: a disabled person with no scans today has
            # no row in the day log but is still part of the headcount.
            "employees": sum(1 for e in employees if e.active),
            "disabled": sum(1 for e in employees if not e.active),
            "present": sum(1 for r in rows if r["active"] and r["records"] > 0),
            "inside": len(on_site),
            "on_break": sum(1 for r in on_site if r["on_break"]),
            "late": len(late),
            "absent": len(absent),
            "on_leave": sum(1 for r in rows if r["on_leave"] and r["active"]),
            "pending_leave": pending_leave,
        },
        "on_site": on_site,
        "in_now": on_site,
        "late": late,
        "absent": absent,
        "per_employee": rows,
        "notifications": notifications,
        "leave_requests": leave_rows(pending_only=True),
        "activity": _activity(records, day),
        "status": system_status(records),
    }


# ---------- leave requests ----------

def leave_state_for(employee, day):
    """pending / approved for that employee and day, or None."""
    row = LeaveRequest.objects.filter(employee=employee, day=day).first()
    if row is None or row.status in (LeaveRequest.REJECTED, LeaveRequest.WITHDRAWN):
        return None
    return row.status


def request_leave(employee, day, note=""):
    """Ask for a day off. Returns (request, problem); problem is "" when it was made."""
    today = timezone.localdate()
    if day is None:
        return None, "Pick a day."
    if day < today:
        return None, "That day has already passed."
    if day > today + dt.timedelta(days=365):
        return None, "Pick a day inside the next year."
    if not schedule_payload(day)["working_day"]:
        return None, "That day is already a rest day."
    start, end = day_bounds(day)
    if AttendanceRecord.objects.filter(
        employee=employee, recorded_at__gte=start, recorded_at__lt=end
    ).exists():
        return None, "You already have attendance recorded on that day."
    existing = LeaveRequest.objects.filter(employee=employee, day=day).first()
    if existing is not None:
        if existing.status == LeaveRequest.PENDING:
            return None, "That day is already waiting for an answer."
        if existing.status == LeaveRequest.APPROVED:
            return None, "That day is already approved."
        existing.status = LeaveRequest.PENDING
        existing.note = note
        existing.decided_at = None
        existing.save(update_fields=["status", "note", "decided_at"])
        return existing, ""
    return LeaveRequest.objects.create(employee=employee, day=day, note=note), ""


def edit_leave(employee, leave_id, day, note=""):
    """Change the day or the reason on a request that is still waiting.

    Returns (request, problem); problem is "" when the change was saved. The same rules as
    asking apply, because a change can turn a fine day into one that is a rest day, in the
    past, or already worked. A request the owner has answered, or one the employee has
    withdrawn, is a record and cannot be changed.
    """
    leave = LeaveRequest.objects.filter(id=leave_id, employee=employee).first()
    if leave is None:
        return None, "That request is not on your list."
    if leave.status != LeaveRequest.PENDING:
        return None, "Only a request that is still waiting can be changed."
    today = timezone.localdate()
    if day is None:
        return None, "Pick a day."
    if day < today:
        return None, "That day has already passed."
    if day > today + dt.timedelta(days=365):
        return None, "Pick a day inside the next year."
    if not schedule_payload(day)["working_day"]:
        return None, "That day is already a rest day."
    start, end = day_bounds(day)
    if AttendanceRecord.objects.filter(
        employee=employee, recorded_at__gte=start, recorded_at__lt=end
    ).exists():
        return None, "You already have attendance recorded on that day."
    clash = LeaveRequest.objects.filter(employee=employee, day=day).exclude(id=leave.id).first()
    if clash is not None:
        return None, "You already have a request for that day."
    leave.day = day
    leave.note = note
    leave.save(update_fields=["day", "note"])
    return leave, ""


def withdraw_leave(employee, leave_id):
    """Take back a request nobody has answered yet. Returns (request, problem).

    It stays on the books as withdrawn rather than being deleted, so the owner can still
    see that the day was asked for and then taken back.
    """
    leave = LeaveRequest.objects.filter(id=leave_id, employee=employee).first()
    if leave is None:
        return None, "That request is not on your list."
    if leave.status != LeaveRequest.PENDING:
        return None, "Only a request that is still waiting can be cancelled."
    leave.status = LeaveRequest.WITHDRAWN
    leave.decided_at = timezone.now()
    leave.save(update_fields=["status", "decided_at"])
    return leave, ""


def decide_leave(leave_id, approve):
    """Approve or reject a request. Returns (request, problem)."""
    leave = LeaveRequest.objects.filter(id=leave_id).select_related("employee").first()
    if leave is None:
        return None, "That request is gone."
    if leave.status != LeaveRequest.PENDING:
        return leave, "That request was already answered."
    leave.status = LeaveRequest.APPROVED if approve else LeaveRequest.REJECTED
    leave.decided_at = timezone.now()
    leave.save(update_fields=["status", "decided_at"])
    return leave, ""


def _leave_row(row):
    return {
        "id": row.id,
        "employee_id": row.employee_id,
        "name": row.employee.name,
        "initials": _initials(row.employee.name),
        "day": row.day.isoformat(),
        "day_label": date_label(row.day),
        "short_label": short_date_label(row.day),
        "note": row.note,
        "status": row.status,
        "status_label": row.get_status_display(),
        "asked": short_date_label(timezone.localtime(row.created_at).date()),
        # What the row's second line says, so the page can repaint it after an edit.
        "meta": (
            f"{row.note} \u00b7 asked {short_date_label(timezone.localtime(row.created_at).date())}"
            if row.note else f"asked {short_date_label(timezone.localtime(row.created_at).date())}"
        ),
    }


def leave_row(row):
    """One request as the pages read it."""
    return _leave_row(row)


def leave_rows(pending_only=False):
    """Leave requests for the owner, soonest day first."""
    rows = LeaveRequest.objects.select_related("employee").order_by("day", "employee__name")
    if pending_only:
        rows = rows.filter(status=LeaveRequest.PENDING)
    return [_leave_row(row) for row in rows[:60]]


def leave_recent_rows(limit=8):
    """Requests that are no longer waiting: answered, or withdrawn by the employee."""
    rows = (
        LeaveRequest.objects.select_related("employee")
        .exclude(status=LeaveRequest.PENDING)
        .order_by("-day", "employee__name")[:limit]
    )
    return [_leave_row(row) for row in rows]


def employee_leave_rows(employee):
    """One employee's own requests, newest day first."""
    rows = (
        LeaveRequest.objects.filter(employee=employee)
        .order_by("-day")[:24]
    )
    return [_leave_row(row) for row in rows]


# ---------- one employee's month ----------

def _month_bounds(year, month):
    first = dt.date(year, month, 1)
    last = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    return first, last


def _started_on(employee):
    """The local date the account was created. Earlier days are not the person's yet."""
    if employee is None or employee.created_at is None:
        return None
    return timezone.localtime(employee.created_at).date()


def _day_status(facts, payload, day, today, live, leave_state=None, started_on=None):
    """(label, kind) for one day of an employee's month."""
    if not payload["working_day"]:
        return "Rest day", "rest"
    if facts["records"] == 0 and started_on is not None and day < started_on:
        return "Not yet started", "muted"
    if facts["records"] == 0:
        if leave_state == LeaveRequest.APPROVED:
            return "On leave", "leave"
        if leave_state == LeaveRequest.PENDING:
            return "Leave requested", "muted"
        if day > today:
            return "Not yet", "muted"
        if day == today and _before_check_in(payload, timezone.localtime()):
            return "Not started", "muted"
        return "Absent", "absent"
    if facts["late_minutes"] > 0:
        return f"Late by {facts['late_minutes']} min", "late"
    if facts["on_break"]:
        return "On break", "info"
    if facts["inside"] and live:
        return "In progress", "info"
    if facts["check_out"]:
        return "On time", "ok"
    return "No check-out", "warn"


def day_detail(employee, day, today=None):
    """One day, read from the snapshot on its records so old days keep their hours."""
    today = today or timezone.localdate()
    # There is no background worker: a break nobody ended is closed the moment the day is
    # read, here as well as on the dashboard.
    close_unfinished(day)
    start, end = day_bounds(day)
    recs = list(
        AttendanceRecord.objects.filter(
            employee=employee, recorded_at__gte=start, recorded_at__lt=end
        ).order_by("recorded_at")
    )
    if recs:
        first = recs[0]
        # The record carries the hours that were in force when the scan happened;
        # whether the day was a working day still comes from the schedule.
        payload = {
            "working_day": schedule_payload(day)["working_day"],
            "shift_start": first.shift_start,
            "shift_end": first.shift_end,
            "break_start": first.break_start,
            "break_end": first.break_end,
            "grace_minutes": first.grace_minutes,
        }
    else:
        payload = schedule_payload(day)
    facts = _day_facts(recs, timezone.now(), day == today, payload.get("shift_end"))
    leave_state = leave_state_for(employee, day)
    label, kind = _day_status(facts, payload, day, today, day == today, leave_state,
                              started_on=_started_on(employee))
    return {
        "date": day.isoformat(),
        "label": date_label(day),
        "short": short_date_label(day),
        "status": label,
        "status_kind": kind,
        "shift": shift_label(payload),
        "break_window": break_label(payload),
        "measured_against": measured_against(payload),
        "leave": leave_state,
        **facts,
    }


def month_summary(employee, year=None, month=None, searched_day=None):
    """One employee's month, newest day first, plus the searched day."""
    today = timezone.localdate()
    year = year or today.year
    month = month or today.month
    first, last = _month_bounds(year, month)
    if last > today:
        last = today
    start, end = day_bounds(first)
    _, end = day_bounds(last)

    recs = list(
        AttendanceRecord.objects.filter(
            employee=employee, recorded_at__gte=start, recorded_at__lt=end
        ).order_by("recorded_at")
    )
    by_day = {}
    for record in recs:
        by_day.setdefault(timezone.localtime(record.recorded_at).date(), []).append(record)

    leaves = {}
    for request_row in LeaveRequest.objects.filter(employee=employee, day__gte=first, day__lte=last):
        if request_row.status == LeaveRequest.APPROVED:
            leaves[request_row.day] = LeaveRequest.APPROVED
        elif request_row.status == LeaveRequest.PENDING and request_row.day not in leaves:
            leaves[request_row.day] = LeaveRequest.PENDING

    started_on = _started_on(employee)
    local_now = timezone.localtime()
    rows = []
    worked_days = 0
    late_days = 0
    absent_days = 0
    leave_days = 0
    net_seconds = 0
    overtime_seconds = 0
    day = last
    while day >= first:
        day_recs = by_day.get(day, [])
        payload = schedule_payload(day)
        facts = _day_facts(day_recs, timezone.now(), day == today, payload.get("shift_end"))
        leave_state = leaves.get(day)
        label, kind = _day_status(facts, payload, day, today, day == today, leave_state,
                                  started_on=started_on)
        if day_recs:
            worked_days += 1
        if facts["late_minutes"] > 0:
            late_days += 1
        if leave_state == LeaveRequest.APPROVED and not day_recs:
            leave_days += 1
        if (payload["working_day"] and not day_recs and day <= today
                and not leave_state == LeaveRequest.APPROVED
                and (started_on is None or day >= started_on)
                and not (day == today and _before_check_in(payload, local_now))):
            absent_days += 1
        net_seconds += facts["net_seconds"]
        overtime_seconds += facts["overtime_seconds"]
        rows.append({
            "date": day.isoformat(),
            "short": short_date_label(day),
            "shift": shift_label(payload),
            "status": label,
            "status_kind": kind,
            "is_today": day == today,
            "is_searched": bool(searched_day and searched_day == day),
            "leave": leave_state,
            **facts,
        })
        day -= dt.timedelta(days=1)

    first_record = AttendanceRecord.objects.filter(employee=employee).order_by("recorded_at").first()
    first_recorded_day = (
        timezone.localtime(first_record.recorded_at).date() if first_record else None
    )

    # The arrows stop at the employee's first recorded day, and never run past today.
    _, prev_last = _month_bounds(*_shift_month(year, month, -1))
    next_first, _ = _month_bounds(*_shift_month(year, month, 1))
    can_go_back = bool(first_recorded_day and prev_last >= first_recorded_day)
    can_go_forward = next_first <= today

    searched = None
    if searched_day is not None:
        searched = day_detail(employee, searched_day, today=today)

    return {
        "month": month,
        "year": year,
        "month_label": f"{MONTHS[month - 1]} {year}",
        "is_current_month": (year, month) == (today.year, today.month),
        "prev": _month_key(*_shift_month(year, month, -1)),
        "next": _month_key(*_shift_month(year, month, 1)),
        "can_go_back": can_go_back,
        "can_go_forward": can_go_forward,
        "first_recorded_day": first_recorded_day.isoformat() if first_recorded_day else None,
        "totals": {
            "worked": worked_days,
            "late": late_days,
            "absent": absent_days,
            "leave": leave_days,
            "net": _duration(net_seconds),
            "overtime": _duration(overtime_seconds),
        },
        "days": rows,
        "searched": searched,
        "today": today.isoformat(),
    }


def _shift_month(year, month, delta):
    index = (year * 12 + (month - 1)) + delta
    return index // 12, index % 12 + 1


def _month_key(year, month):
    return f"{year:04d}-{month:02d}"


def employee_today(employee):
    """The panel at the top of My attendance."""
    today = timezone.localdate()
    detail = day_detail(employee, today)
    payload = schedule_payload(today)
    return {
        "detail": detail,
        "shift": shift_label(payload),
        "break_window": break_label(payload),
        "next_step": _next_step(detail, payload),
        "reminder": _checkout_reminder(detail, payload),
    }


def _checkout_reminder(detail, payload):
    """The nudge on the employee's own page when the day has a check-in and no check-out."""
    if not payload or not payload.get("working_day") or not payload.get("shift_end"):
        return None
    if not detail.get("check_in") or detail.get("check_out"):
        return None
    now = timezone.localtime()
    due = dt.datetime.combine(now.date(), payload["shift_end"]) + dt.timedelta(
        minutes=settings.MISSING_CHECKOUT_REMINDER_MINUTES
    )
    if now.replace(tzinfo=None) < due:
        return None
    return (f"Your shift ended at {_fmt_time(payload['shift_end'])} and you have not checked out. "
            "Check out before you leave so the day is complete.")


def _next_step(detail, payload):
    if not payload["working_day"]:
        return "Today is a rest day. A scan still records, but the day is never counted absent."
    if detail["records"] == 0:
        return "Your next scan is your check-in."
    if detail["on_break"]:
        return "Your next scan ends your break."
    if detail["check_out"]:
        return "Your day is complete. Nothing more to scan today."
    if payload.get("break_start") and payload.get("break_end"):
        return "Your next scan is your check-out. Inside the break window it starts or ends your break instead."
    return "Your next scan is your check-out."


def schedule_edit_rows():
    """The seven weekday rows, formatted for the schedule screen's inputs."""
    rows = []
    for row in schedule_rows():
        rows.append({
            "weekday": row.weekday,
            "name": WEEKDAYS[row.weekday],
            "working_day": row.working_day,
            "shift_start": _fmt_time(row.shift_start),
            "shift_end": _fmt_time(row.shift_end),
            "break_start": _fmt_time(row.break_start),
            "break_end": _fmt_time(row.break_end),
            "grace_minutes": row.grace_minutes,
            "net": _duration(row.net_minutes() * 60),
        })
    return rows


# ---------- the week ----------

def _week_start(day):
    """The Monday of the week a date sits in."""
    return day - dt.timedelta(days=day.weekday())


def _week_bounds(day):
    start = _week_start(day)
    return start, start + dt.timedelta(days=6)


def _week_short_label(start, end):
    if start.month == end.month:
        return f"{start.day} - {end.day} {SHORT_MONTHS[end.month - 1]}"
    return (
        f"{start.day} {SHORT_MONTHS[start.month - 1]} - "
        f"{end.day} {SHORT_MONTHS[end.month - 1]}"
    )


def _week_label(start, end):
    if start.month == end.month:
        return (
            f"{SHORT_WEEKDAYS[start.weekday()]} {start.day} - "
            f"{SHORT_WEEKDAYS[end.weekday()]} {end.day} {MONTHS[end.month - 1]} {end.year}"
        )
    return (
        f"{SHORT_WEEKDAYS[start.weekday()]} {start.day} {SHORT_MONTHS[start.month - 1]} - "
        f"{SHORT_WEEKDAYS[end.weekday()]} {end.day} {SHORT_MONTHS[end.month - 1]} {end.year}"
    )


def _week_navigation(start, end, today, can_go_back, forward_limit):
    return {
        "week_start": start.isoformat(),
        "week_end": end.isoformat(),
        "prev": (start - dt.timedelta(days=7)).isoformat(),
        "next": (start + dt.timedelta(days=7)).isoformat(),
        "short_label": _week_short_label(start, end),
        "label": _week_label(start, end),
        "year": str(end.year),
        "is_current_week": start == _week_start(today),
        "can_go_back": bool(can_go_back),
        "can_go_forward": start < forward_limit,
    }


def _week_forward_limit(employee=None):
    """The furthest Monday the forward arrow may reach.

    Forward has to reach a request the employee made for a future week, or the thing he
    is waiting on cannot be seen; and it must not run into weeks that are empty by
    construction.
    """
    today = timezone.localdate()
    limit = _week_start(today)
    rows = LeaveRequest.objects.filter(
        status__in=[LeaveRequest.APPROVED, LeaveRequest.PENDING]
    )
    if employee is not None:
        rows = rows.filter(employee=employee)
    furthest = rows.order_by("-day").first()
    if furthest is not None:
        limit = max(limit, _week_start(furthest.day))
    return limit


def _live_leave(rows):
    """{day: state} and {day: note} for the requests the week is allowed to show."""
    states, notes = {}, {}
    for row in rows:
        if row.status == LeaveRequest.APPROVED:
            states[row.day] = LeaveRequest.APPROVED
        elif row.status == LeaveRequest.PENDING and row.day not in states:
            states[row.day] = LeaveRequest.PENDING
        else:
            continue
        notes[row.day] = row.note or ""
    return states, notes


def _leave_label(state, note):
    if not state:
        return ""
    word = "approved" if state == LeaveRequest.APPROVED else "waiting for approval"
    return f"{note} · {word}" if note else word


def _day_payload(day, recs):
    """The hours that day actually ran on: the record's own snapshot when there is one.

    An old day keeps the shift it was worked on, never the schedule as it stands now.
    Whether the day was a working day still comes from the schedule.
    """
    payload = schedule_payload(day)
    if not recs:
        return payload
    first = recs[0]
    grace = first.grace_minutes if first.grace_minutes is not None else payload["grace_minutes"]
    return {
        "weekday": payload["weekday"],
        "working_day": payload["working_day"],
        "shift_start": first.shift_start or payload["shift_start"],
        "shift_end": first.shift_end or payload["shift_end"],
        "break_start": first.break_start or payload["break_start"],
        "break_end": first.break_end or payload["break_end"],
        "grace_minutes": grace,
    }


# The status words come from _day_status, with its own kind names; these are the badge
# tones app.css actually has. A waiting request gets the blue one of its own.
_WEEK_BADGE = {
    "rest": "muted",
    "muted": "muted",
    "leave": "leave",
    "absent": "danger",
    "late": "warn",
    "info": "info",
    "ok": "ok",
    "warn": "warn",
    "out": "out",
}


def week_summary(employee, anchor=None, picked_day=None):
    """Seven days, Monday first: the employee's own week.

    The month table's statuses are reused as they are, so a day reads the same word here
    as it did there; nothing about how a day is classified changes.
    """
    today = timezone.localdate()
    start, end = _week_bounds(anchor or today)
    # A week past the forward limit is clamped, not shown empty: the arrow stops there,
    # and a typed date should land on the furthest week that has something to see.
    limit = _week_forward_limit(employee)
    if start > limit:
        start, end = _week_bounds(limit)
    for offset in range(7):
        close_unfinished(start + dt.timedelta(days=offset))
    first_bound, _ = day_bounds(start)
    _, last_bound = day_bounds(end)

    records = list(
        AttendanceRecord.objects.filter(
            employee=employee, recorded_at__gte=first_bound, recorded_at__lt=last_bound
        ).order_by("recorded_at")
    )
    by_day = {}
    for record in records:
        by_day.setdefault(timezone.localtime(record.recorded_at).date(), []).append(record)

    states, notes = _live_leave(
        LeaveRequest.objects.filter(employee=employee, day__gte=start, day__lte=end)
    )

    started_on = _started_on(employee)
    local_now = timezone.localtime()
    now = timezone.now()
    rows = []
    totals = {"worked": 0, "late": 0, "absent": 0, "leave": 0, "rest": 0,
              "net_seconds": 0, "overtime_seconds": 0}
    for offset in range(7):
        day = start + dt.timedelta(days=offset)
        day_recs = by_day.get(day, [])
        payload = _day_payload(day, day_recs)
        facts = _day_facts(day_recs, now, day == today, payload.get("shift_end"))
        leave_state = states.get(day)
        label, kind = _day_status(facts, payload, day, today, day == today, leave_state,
                                  started_on=started_on)
        badge = "pending" if label == "Leave requested" else _WEEK_BADGE.get(kind, "muted")
        is_rest = not payload["working_day"]
        if day_recs:
            totals["worked"] += 1
        if facts["late_minutes"] > 0:
            totals["late"] += 1
        if label == "Absent":
            totals["absent"] += 1
        if leave_state == LeaveRequest.APPROVED and not day_recs:
            totals["leave"] += 1
        if is_rest:
            totals["rest"] += 1
        totals["net_seconds"] += facts["net_seconds"]
        totals["overtime_seconds"] += facts["overtime_seconds"]
        rows.append({
            "date": day.isoformat(),
            "iso": day.isoformat(),
            "dow": SHORT_WEEKDAYS[day.weekday()],
            "day_number": day.day,
            "short": short_date_label(day),
            "shift": shift_label(payload),
            "break_window": break_label(payload),
            "status": label,
            "status_kind": kind,
            "badge": badge,
            "is_today": day == today,
            "is_future": day > today,
            "is_rest": is_rest,
            "is_picked": bool(picked_day and picked_day == day),
            "leave": leave_state,
            "leave_note": notes.get(day, ""),
            "leave_label": _leave_label(leave_state, notes.get(day, "")),
            **facts,
        })

    first_record = AttendanceRecord.objects.filter(employee=employee).order_by("recorded_at").first()
    first_recorded_day = (
        timezone.localtime(first_record.recorded_at).date() if first_record else None
    )
    can_go_back = bool(first_recorded_day and _week_start(first_recorded_day) < start)
    navigation = _week_navigation(start, end, today, can_go_back, limit)
    navigation["picked_iso"] = (
        picked_day.isoformat() if picked_day and start <= picked_day <= end else ""
    )
    return {
        **navigation,
        "days": rows,
        "totals": {
            "worked": totals["worked"],
            "late": totals["late"],
            "absent": totals["absent"],
            "leave": totals["leave"],
            "rest": totals["rest"],
            "net": _duration(totals["net_seconds"]),
            "overtime": _duration(totals["overtime_seconds"]),
        },
    }


def _owner_status(facts, payload, day, today, live, leave_state, started_on, active):
    """(word, tone) for one person's day in the owner's week.

    The precedence is the one the day table uses, with two differences the grid needs:
    a future day is empty rather than "Not yet", and a deactivated person with no scans
    shows nothing at all.
    """
    records = facts["records"]
    if not active and records == 0:
        return "", None
    if not payload["working_day"]:
        return "Rest", "muted"
    if records == 0 and started_on is not None and day < started_on:
        return "Not started", "muted"
    if records == 0 and leave_state == LeaveRequest.APPROVED:
        return "On leave", "leave"
    if records == 0 and leave_state == LeaveRequest.PENDING:
        return "Requested", "pending"
    if records == 0 and day > today:
        return "", None
    if records == 0 and day == today and _before_check_in(payload, timezone.localtime()):
        return "Not started", "muted"
    if records == 0:
        return "Absent", "danger"
    if facts["late_minutes"] > 0:
        return f"Late {facts['late_minutes']}m", "warn"
    if facts["on_break"]:
        return "On break", "info"
    if facts["inside"] and live:
        return "In", "ok"
    if facts["inside"]:
        return "No check-out", "warn"
    if facts["check_out"]:
        return "Out", "out"
    return "No check-out", "warn"


def owner_week_summary(anchor=None):
    """The same seven days for everybody: people down, days across."""
    today = timezone.localdate()
    start, end = _week_bounds(anchor or today)
    for offset in range(7):
        close_unfinished(start + dt.timedelta(days=offset))
    first_bound, _ = day_bounds(start)
    _, last_bound = day_bounds(end)
    now = timezone.now()

    records = list(
        AttendanceRecord.objects.filter(
            recorded_at__gte=first_bound, recorded_at__lt=last_bound
        ).order_by("recorded_at")
    )
    by_person = {}
    for record in records:
        day = timezone.localtime(record.recorded_at).date()
        by_person.setdefault(record.employee_id, {}).setdefault(day, []).append(record)

    states = {}
    for row in LeaveRequest.objects.filter(day__gte=start, day__lte=end):
        if row.status in (LeaveRequest.APPROVED, LeaveRequest.PENDING):
            states[(row.employee_id, row.day)] = row.status

    employees = list(Employee.objects.filter(deleted_at__isnull=True).order_by("-active", "name"))
    started = {emp.id: _started_on(emp) for emp in employees}

    days = []
    for offset in range(7):
        day = start + dt.timedelta(days=offset)
        days.append({
            "iso": day.isoformat(),
            "dow": SHORT_WEEKDAYS[day.weekday()],
            "day_number": day.day,
            "short": short_date_label(day),
            "is_today": day == today,
            "is_rest": not schedule_payload(day)["working_day"],
            "present": 0, "late": 0, "absent": 0, "on_leave": 0, "requested": 0,
            "net": None, "net_seconds": 0,
        })

    people = []
    totals = {"late": 0, "absent": 0, "on_leave": 0, "requested": 0, "net_seconds": 0}
    for emp in employees:
        recs_by_day = by_person.get(emp.id, {})
        if not emp.active and not recs_by_day:
            continue  # a deactivated person with nothing that week: no row
        cells = []
        week_seconds = 0
        late_days = 0
        absent_days = 0
        for index, day in enumerate(start + dt.timedelta(days=offset) for offset in range(7)):
            day_recs = recs_by_day.get(day, [])
            payload = _day_payload(day, day_recs)
            facts = _day_facts(day_recs, now, day == today, payload.get("shift_end"))
            label, kind = _owner_status(facts, payload, day, today, day == today,
                                        states.get((emp.id, day)), started.get(emp.id),
                                        emp.active)
            # The day's own date rides along with the cell so the template can link it
            # without zipping two lists.
            cells.append({"status": label, "kind": kind, "net": facts["net"],
                          "net_seconds": facts["net_seconds"], "iso": day.isoformat(),
                          "short": short_date_label(day), "rest": not payload["working_day"]})
            week_seconds += facts["net_seconds"]
            column = days[index]
            column["net_seconds"] += facts["net_seconds"]
            if day_recs:
                column["present"] += 1
            if facts["late_minutes"] > 0:
                column["late"] += 1
                totals["late"] += 1
                late_days += 1
            if label == "Absent":
                column["absent"] += 1
                totals["absent"] += 1
                absent_days += 1
            if label == "On leave":
                column["on_leave"] += 1
                totals["on_leave"] += 1
            if label == "Requested":
                column["requested"] += 1
                totals["requested"] += 1
        people.append({
            "employee_id": emp.id,
            "name": emp.name,
            "initials": _initials(emp.name),
            "hue": _hue(emp.name),
            "username": emp.username or "",
            "active": emp.active,
            "cells": cells,
            "week_net": _duration(week_seconds),
            "week_net_seconds": week_seconds,
            "late_days": late_days,
            "absent_days": absent_days,
        })
        totals["net_seconds"] += week_seconds

    for column in days:
        column["net"] = _duration(column["net_seconds"]) if column["net_seconds"] else None

    first_record = AttendanceRecord.objects.order_by("recorded_at").first()
    earliest = timezone.localtime(first_record.recorded_at).date() if first_record else None
    can_go_back = bool(earliest and _week_start(earliest) < start)
    navigation = _week_navigation(start, end, today, can_go_back, _week_forward_limit())
    return {
        **navigation,
        "days": days,
        "people": people,
        "totals": {
            "employees": len(people),
            "late": totals["late"],
            "absent": totals["absent"],
            "on_leave": totals["on_leave"],
            "requested": totals["requested"],
            "net": _duration(totals["net_seconds"]),
            "net_seconds": totals["net_seconds"],
        },
    }
