import datetime as dt
import re
import secrets

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from . import face_client
from .models import AttendanceRecord, AuditLog, Employee, FixRequest, LeaveRequest, Schedule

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

def in_break_window(local_time, payload):
    """Whether the clock is inside the configured break window.

    Only ever used to decide what to say. The window never decides what a punch means:
    that is the person's choice and it is stored with the punch.
    """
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


# ---------- punches ----------
#
# A punch has one meaning and the person gives it: check in, start break, end break,
# check out. The face only says who is standing there. Nothing here reads the clock to
# decide what a punch was, and nothing is written without the person choosing it.

PUNCH_LABELS = {
    AttendanceRecord.CHECK_IN: "Check in",
    AttendanceRecord.BREAK_START: "Start break",
    AttendanceRecord.BREAK_END: "End break",
    AttendanceRecord.CHECK_OUT: "Check out",
}
PUNCH_VERBS = {
    AttendanceRecord.CHECK_IN: "Checked in",
    AttendanceRecord.BREAK_START: "Break started",
    AttendanceRecord.BREAK_END: "Break ended",
    AttendanceRecord.CHECK_OUT: "Checked out",
}
# A check-out this soon after the check-in ends a day that has only just started, so it is
# asked about rather than recorded.
SHORT_DAY_MINUTES = 30
# A break shorter than this is almost always a mistap, so ending it is asked about.
SHORT_BREAK_MINUTES = 2
# A break shorter than this does not count: it is not the day's break, and the time counts
# as work. The card says so in one sentence instead of quietly dropping it.
MIN_BREAK_MINUTES = 5
# Undo stays open for this long after a punch.
UNDO_SECONDS = 60
# The day guiding the person: a nudge this long before the break window opens, this long
# before the break ends, and this long before the shift ends. All of them only change
# what the page offers; none of them writes anything.
BREAK_REMINDER_MINUTES = 5
SHIFT_END_REMINDER_MINUTES = 10
# Checking out this long before the shift ends, with no approved request, asks first.
EARLY_LEAVE_GUARD_MINUTES = 30
# A day still open this long after its shift end is closed on the last punch the person
# made. A check-out that never comes is the one thing that can leave a day open for ever,
# so the app ends the day itself instead of waiting for a punch that is not coming.
AUTO_CLOSE_GRACE_MINUTES = 30


def break_minutes(payload):
    """How long the break is meant to last, taken from the break window on the schedule."""
    if not payload or not payload.get("break_start") or not payload.get("break_end"):
        return 30
    start = dt.datetime.combine(dt.date(2000, 1, 1), payload["break_start"])
    end = dt.datetime.combine(dt.date(2000, 1, 1), payload["break_end"])
    minutes = int((end - start).total_seconds() // 60)
    return minutes if minutes > 0 else 30


def day_records(employee, day=None, include_voided=False):
    """One employee's punches for one day, in order, voided ones left out by default."""
    day = day or timezone.localdate()
    start, end = day_bounds(day)
    qs = AttendanceRecord.objects.filter(
        employee=employee, recorded_at__gte=start, recorded_at__lt=end
    )
    if not include_voided:
        qs = qs.filter(voided=False)
    return list(qs.order_by("recorded_at", "id"))


def punch_state(employee, day=None):
    """Where the day stands, read from the punches themselves."""
    recs = day_records(employee, day)
    by_kind = {}
    for record in recs:
        by_kind.setdefault(record.kind, record)
    last = recs[-1] if recs else None
    check_in = by_kind.get(AttendanceRecord.CHECK_IN)
    check_out = by_kind.get(AttendanceRecord.CHECK_OUT)
    breaks = _break_ranges(recs)
    # A break under the minimum is not a break: it does not count, and its time counts as
    # work. A day can hold more than one break, and the ones that count are added up.
    lengths = [_break_length(start, end) for start, end in breaks]
    counted = [length for length in lengths if length is None or length >= MIN_BREAK_MINUTES]
    break_counts = bool(counted)
    break_minutes = None
    if counted and not any(length is None for length in counted):
        break_minutes = sum(counted)
    # The break still running, if any: the last one, with nothing after it to close it.
    open_break = breaks[-1][0] if breaks and breaks[-1][1] is None else None
    return {
        "records": recs,
        "count": len(recs),
        "check_in": check_in,
        # Each break is read as a range, not as two loose rows: a later punch closes it.
        "breaks": breaks,
        "break_start": breaks[0][0] if breaks else None,
        "break_end": breaks[0][1] if breaks else None,
        "open_break": open_break,
        "check_out": check_out,
        "on_break": bool(last is not None and last.kind == AttendanceRecord.BREAK_START),
        "checked_in": bool(check_in is not None and check_out is None),
        "break_minutes": break_minutes,
        "break_counts": break_counts,
        "break_taken": break_counts,
        "done": check_out is not None,
        "last": last,
    }


def _minutes_between(earlier, later):
    return int((later - earlier).total_seconds() // 60)


def _punch_badge(state, payload):
    if state["done"]:
        return "Day complete", "ok"
    if state["on_break"]:
        return "On break", "info"
    if state["checked_in"]:
        return "Checked in", "ok"
    if payload and payload.get("working_day") is False:
        return "Rest day", "rest"
    return "Not checked in yet", "muted"


def _punch_state_line(state, payload, local_now):
    """One plain sentence: what the day looks like right now."""
    if state["done"]:
        return f"You checked out at {_fmt(state['check_out'].recorded_at)}. Your day is complete."
    if state["on_break"]:
        window = break_label(payload)
        return (f"On break since {_fmt(state['open_break'].recorded_at)}. "
                + (f"Your break window is {window}." if window else "Take your time."))
    if state["checked_in"]:
        line = f"Checked in at {_fmt(state['check_in'].recorded_at)}."
        if state["break_taken"]:
            return line + f" Break taken so far: {state['break_minutes']} min."
        window = break_label(payload)
        if window:
            return line + f" Your break window is {window}."
        return line
    if payload and payload.get("working_day") is False:
        return "Today is a rest day. You can still record a punch if you work it."
    if payload and payload.get("shift_start"):
        return f"Not checked in yet. Shift starts {_fmt_time(payload['shift_start'])}."
    return "Not checked in yet."


def _punch_primary(state, payload, local_now):
    """The one action the day is actually waiting for, or None when nothing is due.

    A big button is a claim about what to do next, so it is only ever the punch that is
    due at that moment: the check-in before the day starts, the break inside the window,
    and the check-out once the shift is ending. In the middle of a shift nothing is
    promoted, and every punch that could apply stays on the page beside it.
    """
    if state["done"]:
        return None
    if payload and payload.get("working_day") is False:
        # A rest day records nothing, so the page does not offer a button that would fail.
        return None
    if state["on_break"]:
        return AttendanceRecord.BREAK_END
    if not state["checked_in"]:
        return AttendanceRecord.CHECK_IN
    if in_break_window(local_now, payload):
        return AttendanceRecord.BREAK_START
    if _checkout_due(payload, local_now):
        return AttendanceRecord.CHECK_OUT
    return None


def _checkout_due(payload, local_now):
    """Whether checking out is the punch the day is waiting for.

    It is, in the last few minutes before the shift ends and for the rest of the evening:
    that is when leaving is the thing on the person's mind. A day with no shift end has
    nothing to wait for, so the check-out stays the one button there.
    """
    if not payload or not payload.get("shift_end"):
        return True
    ends = _aware(local_now.date(), payload["shift_end"])
    return local_now >= ends - dt.timedelta(minutes=SHIFT_END_REMINDER_MINUTES)


def _punch_secondary(state, payload, primary):
    """The other actions that make sense today, in the order they usually happen.

    Every action that could apply is offered beside the highlighted one, even one that is
    out of order: the server asks a question before recording those, so the person is never
    stopped by a missing button.
    """
    if payload and payload.get("working_day") is False:
        # Nothing is offered on a rest day: the server records nothing either.
        return []
    kinds = []
    if not state["checked_in"] and not state["done"]:
        kinds.append(AttendanceRecord.CHECK_IN)
    if not state["done"] and not state["on_break"]:
        kinds.append(AttendanceRecord.BREAK_START)
    if state["on_break"]:
        kinds.append(AttendanceRecord.BREAK_END)
    if not state["done"]:
        kinds.append(AttendanceRecord.CHECK_OUT)
    seen = []
    for kind in kinds:
        if kind != primary and kind not in seen:
            seen.append(kind)
    return seen


def _punch_note(state, payload, primary):
    """The line under the buttons that explains why one of them is the big one."""
    if primary is None:
        if payload and payload.get("working_day") is False:
            return "Today is a rest day, so there is nothing to punch."
        if not state["done"]:
            return ("Nothing is due right now. Check out is there when your shift ends, and "
                    "the rest are beside it. Nothing is saved until you tap.")
        return "Nothing more to record today. Every punch is on this page."
    if primary == AttendanceRecord.CHECK_IN:
        return ("Check in is highlighted because your day has not started. The other "
                "actions are still there if you need them. Nothing is saved until you tap.")
    if primary == AttendanceRecord.BREAK_END:
        return "End break is highlighted because you are on break. Nothing is saved until you tap."
    if primary == AttendanceRecord.BREAK_START:
        return ("Start break is highlighted because your break window is open. Check out is "
                "there if you are leaving. Nothing is saved until you tap.")
    return ("Check out is highlighted because your day is still open. Start break is there "
            "if you have not taken yours. Nothing is saved until you tap.")


def punch_panel(employee, day=None, payload=None):
    """Everything the kiosk and the employee page need to show one person's next punch."""
    day = day or timezone.localdate()
    local_now = timezone.localtime()
    payload = payload or day_hours(employee, day)
    state = punch_state(employee, day)
    primary = _punch_primary(state, payload, local_now)
    badge, badge_kind = _punch_badge(state, payload)
    secondary = _punch_secondary(state, payload, primary)
    return {
        "employee_id": employee.id,
        "name": employee.name,
        "initials": _initials(employee.name),
        "date_label": date_label(day),
        "badge": badge,
        "badge_kind": badge_kind,
        "state_line": _punch_state_line(state, payload, local_now),
        "primary": ({"kind": primary, "label": PUNCH_LABELS[primary]} if primary else None),
        "secondary": [{"kind": kind, "label": PUNCH_LABELS[kind]} for kind in secondary],
        "note": _punch_note(state, payload, primary),
        "shift": shift_label(payload),
        "break_window": break_label(payload) or "",
        "working_day": bool(payload.get("working_day")),
        "done": state["done"],
        "on_break": state["on_break"],
        "checked_in": state["checked_in"],
        "break_taken": state["break_taken"],
        "check_in": _fmt(state["check_in"].recorded_at) if state["check_in"] else "",
        "check_out": _fmt(state["check_out"].recorded_at) if state["check_out"] else "",
    }


def punch_guard(kind, state, payload, local_now):
    """The question to ask before an out-of-order or absurdly close action, or None.

    Returning a question never writes anything: the page shows it, and only a second call
    that says "yes, I meant it" records the punch.
    """
    if kind == AttendanceRecord.CHECK_OUT and state["check_in"] is not None:
        minutes = max(0, _minutes_between(state["check_in"].recorded_at, timezone.now()))
        if minutes < SHORT_DAY_MINUTES:
            shift_end = _fmt_time(payload.get("shift_end")) if payload else ""
            ago = "1 minute" if minutes == 1 else f"{minutes} minutes"
            return {
                "title": "Check out now?",
                "body": (f"You checked in at {_fmt(state['check_in'].recorded_at)}. That was {ago} "
                         f"ago" + (f", and your shift ends at {shift_end}." if shift_end else ".")),
                "chip": f"Checking out now records a {_duration(minutes * 60)} day.",
                "confirm": "Check out anyway",
                "cancel": "Stay checked in",
                "footnote": ("Nothing changes until you pick one. This question appears whenever a "
                             "check-out would end a day that has only just started."),
            }
    if kind == AttendanceRecord.CHECK_OUT and state["check_in"] is not None:
        shift_end = payload.get("shift_end") if payload else None
        if shift_end:
            now = timezone.localtime()
            ends = _aware(now.date(), shift_end)
            early = _minutes_between(now, ends)
            if early > EARLY_LEAVE_GUARD_MINUTES and not approved_leave(
                    state["check_in"].employee, now.date()):
                return {
                    "title": "Leave early?",
                    "body": (f"You are leaving {_duration(early * 60)} before your shift ends at "
                             f"{_fmt_time(shift_end)}, and you have not asked to leave early."),
                    "chip": f"Checking out now records a {_duration(_minutes_between(state['check_in'].recorded_at, timezone.now()) * 60)} day, marked as leaving early.",
                    "confirm": "Check out anyway",
                    "cancel": "Stay checked in",
                    "footnote": ("Nothing changes until you pick one. The owner sees that you left "
                                 "early either way, with the minutes."),
                }
    if kind == AttendanceRecord.BREAK_START and state["check_in"] is None:
        return {
            "title": "Start a break without checking in?",
            "body": "You have not checked in today, so there is no day for the break to sit in.",
            "chip": "The break is recorded, but nothing is counted until you check in.",
            "confirm": "Start the break anyway",
            "cancel": "Check in first",
            "footnote": "Nothing changes until you pick one.",
        }
    if kind == AttendanceRecord.BREAK_END and state["open_break"] is not None:
        minutes = max(0, _minutes_between(state["open_break"].recorded_at, timezone.now()))
        if minutes < SHORT_BREAK_MINUTES:
            ago = "1 minute" if minutes == 1 else f"{minutes} minutes"
            return {
                "title": "End the break now?",
                "body": f"You started your break at {_fmt(state['open_break'].recorded_at)}, {ago} ago.",
                "chip": f"That records a {_duration(minutes * 60)} break.",
                "confirm": "End it anyway",
                "cancel": "Stay on break",
                "footnote": "Nothing changes until you pick one.",
            }
    return None


def punch_receipt(record, now=None):
    """What the person sees after a punch landed: the time, the verdict, and the undo."""
    now = now or timezone.now()
    local = timezone.localtime(record.recorded_at)
    payload = {
        "working_day": True,
        "shift_start": record.shift_start,
        "shift_end": record.shift_end,
        "break_start": record.break_start,
        "break_end": record.break_end,
    }
    if record.kind == AttendanceRecord.CHECK_IN:
        if record.is_late:
            line = f"Late by {record.late_minutes} min. Your shift started at {_fmt_time(record.shift_start)}."
        else:
            line = f"On time. Your shift runs {shift_label(payload)}."
    elif record.kind == AttendanceRecord.BREAK_START:
        window = break_label(payload)
        line = f"Break started. Your break window is {window}." if window else "Break started."
    elif record.kind == AttendanceRecord.BREAK_END:
        minutes = None
        started = AttendanceRecord.objects.filter(
            employee=record.employee, kind=AttendanceRecord.BREAK_START,
            recorded_at__lt=record.recorded_at, recorded_at__gte=record.recorded_at - dt.timedelta(hours=12),
        ).order_by("-recorded_at").first()
        if started is not None:
            minutes = max(0, _minutes_between(started.recorded_at, record.recorded_at))
        line = f"Break ended. That break was {minutes} min." if minutes is not None else "Break ended."
    else:
        state = punch_state(record.employee, timezone.localtime(record.recorded_at).date())
        facts = _day_facts(state["records"], now, False, record.shift_end)
        early = _early_minutes(record)
        if early > 0:
            line = f"Checked out {_duration(early * 60)} before your shift ends."
        else:
            line = f"Checked out. Your day comes to {_duration(facts['net_seconds'])}."
    seconds_left = max(0, UNDO_SECONDS - int((now - record.recorded_at).total_seconds()))
    return {
        "record_id": record.id,
        "kind": record.kind,
        "verb": PUNCH_VERBS[record.kind],
        "time": local.strftime("%H:%M"),
        "date_label": date_label(local.date()),
        "line": line,
        "late": record.is_late,
        "late_minutes": record.late_minutes,
        "undo_seconds": seconds_left,
        "name": record.employee.name,
        "initials": _initials(record.employee.name),
    }


def _punch_now_conflict(kind, state):
    """Why this action cannot be recorded at all, in words, or None."""
    if state["done"]:
        if state["check_out"].source == AttendanceRecord.SOURCE_AUTO:
            return ("Your day was closed automatically at "
                    f"{_fmt(state['check_out'].recorded_at)} because it was not checked out. "
                    "Ask the owner to fix it if that time is wrong.")
        return ("Your day is already closed at "
                f"{_fmt(state['check_out'].recorded_at)}. Nothing more to record today.")
    if kind == AttendanceRecord.CHECK_IN and state["check_in"] is not None:
        return (f"You are already checked in since {_fmt(state['check_in'].recorded_at)}. "
                "Take your break or check out instead.")
    if kind == AttendanceRecord.BREAK_START and state["on_break"]:
        return (f"You are on a break since {_fmt(state['open_break'].recorded_at)}. "
                "End it before you start another one.")
    if kind == AttendanceRecord.BREAK_END and not state["on_break"]:
        return "You are not on a break right now, so there is nothing to end."
    if kind == AttendanceRecord.CHECK_OUT and state["check_in"] is None:
        return "You have not checked in today, so there is nothing to check out of."
    return None


def record_punch(employee_id, kind, score, source=AttendanceRecord.SOURCE_KIOSK, confirm=False):
    """Record one punch of the kind the person chose.

    Returns (record, status, extra). status is None when it was written; otherwise
    "rest_day", "too_early", "inactive", "unknown_kind", "not_now" (with a message in
    extra) or "confirm" (with the question in extra, nothing written).
    """
    if kind not in PUNCH_LABELS:
        return None, "unknown_kind", {}
    now = timezone.now()
    local_now = timezone.localtime(now)
    payload = schedule_payload(local_now.date())
    with transaction.atomic():
        employee = Employee.objects.select_for_update().filter(id=employee_id).first()
        if employee is None or not employee.active or employee.deleted_at is not None:
            return None, "inactive", {}
        if payload and payload.get("working_day") is False:
            return None, "rest_day", {}
        if kind == AttendanceRecord.CHECK_IN:
            earliest = earliest_check_in(payload)
            if earliest is not None and local_now.time() < earliest:
                return None, "too_early", {
                    "shift_start": _clock(payload.get("shift_start")),
                    "earliest": _clock(earliest),
                    "message": (
                        f"Your shift starts at {_clock(payload.get('shift_start'))}. "
                        f"Check-in opens at {_clock(earliest)}, {settings.CHECKIN_EARLY_MINUTES} minutes before."
                    ),
                }
        state = punch_state(employee, local_now.date())
        # A day the app closed on its own is only a fallback for a day nobody ended: the
        # person is here and their own check-out replaces it, so the row the app wrote is
        # marked replaced before theirs is written.
        if (kind == AttendanceRecord.CHECK_OUT and state["check_out"] is not None
                and state["check_out"].source == AttendanceRecord.SOURCE_AUTO):
            state["check_out"].voided = True
            state["check_out"].save(update_fields=["voided"])
            state = punch_state(employee, local_now.date())
        conflict = _punch_now_conflict(kind, state)
        if conflict is not None:
            return None, "not_now", {"message": conflict}
        guard = punch_guard(kind, state, payload, local_now)
        if guard is not None and not confirm:
            return None, "confirm", {"guard": guard, "kind": kind}
        minutes = late_for(local_now, payload) if kind == AttendanceRecord.CHECK_IN else 0
        record = AttendanceRecord.objects.create(
            employee=employee,
            kind=kind,
            recorded_at=now,
            score=score,
            is_late=minutes > 0,
            late_minutes=minutes,
            source=source,
            shift_start=payload["shift_start"],
            shift_end=payload["shift_end"],
            break_start=payload["break_start"],
            break_end=payload["break_end"],
            grace_minutes=payload["grace_minutes"],
        )
    return record, None, {}


def undo_punch(employee_id, record_id, now=None):
    """Take back a punch inside its undo window. The only removal the app allows."""
    now = now or timezone.now()
    record = AttendanceRecord.objects.filter(
        id=record_id, employee_id=employee_id, voided=False
    ).first()
    if record is None:
        return None, "missing"
    if record.source == AttendanceRecord.SOURCE_FIX:
        return None, "fix"
    if (now - record.recorded_at).total_seconds() > UNDO_SECONDS:
        return None, "expired"
    employee = record.employee
    record_id = record.id
    record.delete()
    # Django clears the primary key on delete; the caller still needs to name the punch it
    # took back, and the panel it repaints is the same employee's.
    record.id = record_id
    record.employee = employee
    return record, None


def _aware(day, clock):
    """A local date and time as an aware datetime in the project's timezone."""
    return timezone.make_aware(dt.datetime.combine(day, clock))


def flag_unfinished(day=None):
    """Mark the days that broke a rule.

    A break nobody ended is flagged on the break itself once its window has passed, so the
    owner can see it. No break is ever closed for somebody: a break is only ever the
    person's own. The one punch the app writes itself is the check-out close_stale_days
    places on a day nobody ended, and that row says the app wrote it.
    """
    day = day or timezone.localdate()
    if day > timezone.localtime().date():
        return 0
    start, end = day_bounds(day)
    now = timezone.now()
    changed = 0
    for record in AttendanceRecord.objects.filter(
        recorded_at__gte=start, recorded_at__lt=end, kind=AttendanceRecord.BREAK_START,
        voided=False,
    ).order_by("recorded_at"):
        ended = AttendanceRecord.objects.filter(
            employee_id=record.employee_id, kind=AttendanceRecord.BREAK_END,
            recorded_at__gt=record.recorded_at, recorded_at__lt=end, voided=False,
        ).exists()
        if ended or not record.break_end:
            continue
        window_end = _aware(day, record.break_end)
        if now >= window_end and record.flag != AttendanceRecord.FLAG_BREAK_NOT_ENDED:
            record.flag = AttendanceRecord.FLAG_BREAK_NOT_ENDED
            record.flag_minutes = int((now - window_end).total_seconds() // 60)
            record.save(update_fields=["flag", "flag_minutes"])
            changed += 1
    return changed


def close_stale_days(start=None, end=None, employee=None):
    """Close the days nobody checked out of, once their grace has run out.

    A day still open this long after its shift end is closed at its shift end, so a
    forgotten check-out cannot leave it open for ever, and it cannot read as a day of no
    work either: the hours between the last punch and the end of the shift are the hours
    nobody had to punch for. The row it writes says the app closed the day, so the person
    and the owner both see that the day did not end with a punch of their own, and the
    owner can still correct it through Fix a punch.

    This runs whenever a day is read, so the answer never waits on a background job: the
    same page, opened twice, says the same thing. Returns how many days it closed.
    """
    first = start or timezone.localdate()
    last = end or first
    now = timezone.now()
    today = timezone.localtime(now).date()
    if first > today:
        return 0
    begin, _ = day_bounds(first)
    _, finish = day_bounds(min(last, today))
    records = AttendanceRecord.objects.filter(
        recorded_at__gte=begin, recorded_at__lt=finish, voided=False
    )
    if employee is not None:
        records = records.filter(employee=employee)
    by_day = {}
    for record in records.order_by("recorded_at", "id"):
        key = (record.employee_id, timezone.localtime(record.recorded_at).date())
        by_day.setdefault(key, []).append(record)
    closed = 0
    for (_, day), recs in by_day.items():
        if _close_stale_day(recs, day, now):
            closed += 1
    return closed


def _close_stale_day(recs, day, now):
    """Write the check-out a day never got, on its last punch. True when it wrote one."""
    if any(record.kind == AttendanceRecord.CHECK_OUT for record in recs):
        return False
    # A day the app already closed keeps the row it wrote: closing it twice would be a
    # second check-out nobody made.
    if any(record.source == AttendanceRecord.SOURCE_AUTO for record in recs):
        return False
    if not any(record.kind == AttendanceRecord.CHECK_IN for record in recs):
        return False
    shift_end = _shift_end_of(recs)
    if shift_end is None:
        return False
    ends_at = _aware(day, shift_end)
    if now < ends_at + dt.timedelta(minutes=AUTO_CLOSE_GRACE_MINUTES):
        return False
    last = recs[-1]
    # The day ends at its shift end: that is the honest reading of a day nobody punched
    # out of, and it is never placed before a punch the person did make, so a late break
    # end cannot end up after the check-out. This row is the one the owner can correct.
    closed_at = max(ends_at, last.recorded_at)
    AttendanceRecord.objects.create(
        employee_id=last.employee_id,
        kind=AttendanceRecord.CHECK_OUT,
        recorded_at=closed_at,
        score=last.score,
        source=AttendanceRecord.SOURCE_AUTO,
        flag=AttendanceRecord.FLAG_AUTO_CHECK_OUT,
        flag_minutes=max(0, int((now - ends_at).total_seconds() // 60)),
        shift_start=last.shift_start,
        shift_end=last.shift_end,
        break_start=last.break_start,
        break_end=last.break_end,
        grace_minutes=last.grace_minutes,
    )
    return True


def _worked(recs, now, live):
    """Time on the premises: every stretch between an arrival and a break or a check-out.

    A day with no break scan keeps the whole span, so a skipped break is never
    deducted from the hours. Neither is a break under the minimum: it is not a break.
    """
    total = 0.0
    started = None
    ignored = set()
    for start, end in _break_ranges(recs):
        length = _break_length(start, end)
        if length is not None and length < MIN_BREAK_MINUTES:
            ignored.update({id(start), id(end)})
    for record in recs:
        if id(record) in ignored:
            continue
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


def _break_ranges(recs):
    """Every break of the day, as (start, end) record pairs, in the order they happened.

    A break is never left open across a later punch: the next punch after the break start
    closes it at its own time, so a day reads as the breaks it actually had. Only a day
    whose last punch is the break start has a break with no end, and that is the one case
    the card has to say out loud.
    """
    breaks = []
    started = None
    for record in recs:
        if started is None:
            if record.kind == AttendanceRecord.BREAK_START:
                started = record
            continue
        breaks.append((started, record))
        started = None
    if started is not None:
        breaks.append((started, None))
    return breaks


def _break_length(start, end):
    """How many minutes a break lasted, or None while it is still open."""
    if end is None:
        return None
    return _minutes_between(start.recorded_at, end.recorded_at)


def _day_facts(recs, now, live, shift_end=None):
    """The facts a day row shows, from its scans."""
    check_in = next((r for r in recs if r.kind == AttendanceRecord.CHECK_IN), None)
    check_out = next((r for r in reversed(recs) if r.kind == AttendanceRecord.CHECK_OUT), None)
    breaks = _break_ranges(recs)
    break_start = breaks[0][0] if breaks else None
    break_end = breaks[0][1] if breaks else None
    last = recs[-1] if recs else None
    worked, open_interval = _worked(recs, now, live)
    overtime = _overtime(recs, now, live, shift_end)
    break_text = None
    if breaks:
        # Every break, in order, so a day with two of them reads as two of them.
        break_text = ", ".join(
            f"{_fmt(start.recorded_at)} - " + (_fmt(end.recorded_at) if end is not None else "now")
            for start, end in breaks
        )
        if len(breaks) > 1:
            counted = [length for length in (_break_length(s, e) for s, e in breaks)
                       if length is None or length >= MIN_BREAK_MINUTES]
            break_text += f" ({sum(l for l in counted if l is not None)} min)"
    flags = []
    flag_minutes = 0
    for record in recs:
        if record.flag == AttendanceRecord.FLAG_BREAK_NOT_ENDED:
            flags.append("Break was never ended")
        elif record.flag == AttendanceRecord.FLAG_NO_CHECK_OUT:
            flags.append("No check-out")
        elif record.flag == AttendanceRecord.FLAG_AUTO_CHECK_OUT:
            flags.append("Closed automatically")
    for start, end in breaks:
        if end is None or not start.break_start or not start.break_end:
            continue
        window = (
            dt.datetime.combine(dt.date(2000, 1, 1), start.break_end)
            - dt.datetime.combine(dt.date(2000, 1, 1), start.break_start)
        ).total_seconds()
        over = int(((end.recorded_at - start.recorded_at).total_seconds() - window) // 60)
        if over > 0:
            flag_minutes += over
    if flag_minutes:
        flags.append(f"Break ran {flag_minutes} min past the window")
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
        # The day was ended by the app, not by a punch of the person's own.
        "auto_closed": any(r.flag == AttendanceRecord.FLAG_AUTO_CHECK_OUT for r in recs),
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
        if record.source == AttendanceRecord.SOURCE_AUTO:
            action, tone = "day closed automatically", "warn"
        else:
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
    flag_unfinished(day)
    # A day nobody checked out of is closed before the report reads it, so the dashboard
    # never shows a day as still open once its grace has run out.
    close_stale_days(day)
    start, end = day_bounds(day)
    now = timezone.now()
    live = day == timezone.localdate()
    payload = schedule_payload(day)
    records = list(
        AttendanceRecord.objects.filter(recorded_at__gte=start, recorded_at__lt=end, voided=False)
        .select_related("employee")
        .order_by("recorded_at", "id")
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
            # The owner's log says when a day ended early, and by how much. A day the app
            # closed is not somebody leaving early, so it is left out of both numbers.
            "left_early": (
                _duration(_early_minutes(recs[-1]) * 60)
                if recs and recs[-1].kind == AttendanceRecord.CHECK_OUT
                and recs[-1].source != AttendanceRecord.SOURCE_AUTO
                and _early_minutes(recs[-1]) > 0 else ""
            ),
            "left_early_minutes": (
                _early_minutes(recs[-1])
                if recs and recs[-1].kind == AttendanceRecord.CHECK_OUT
                and recs[-1].source != AttendanceRecord.SOURCE_AUTO else 0
            ),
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
    if facts.get("auto_closed"):
        return "Closed automatically", "warn"
    if facts["check_out"]:
        return "On time", "ok"
    return "No check-out", "warn"


def day_detail(employee, day, today=None):
    """One day, read from the snapshot on its records so old days keep their hours."""
    today = today or timezone.localdate()
    # A break nobody ended is flagged when the day is read, never closed for them. A day
    # nobody checked out of is closed here, once its grace has run out, so every view of
    # the day reads the same closed day.
    flag_unfinished(day)
    close_stale_days(day, employee=employee)
    start, end = day_bounds(day)
    recs = day_records(employee, day)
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
        # A day that ended before its shift did says so, with the minutes: the owner sees
        # it on the log and the person sees it on their week. A day the app closed is not
        # somebody leaving early, so it is left out of both numbers.
        "left_early_minutes": (
            _early_minutes(recs[-1]) if recs and recs[-1].kind == AttendanceRecord.CHECK_OUT
            and recs[-1].source != AttendanceRecord.SOURCE_AUTO else 0
        ),
        "left_early": (
            _duration(_early_minutes(recs[-1]) * 60)
            if recs and recs[-1].kind == AttendanceRecord.CHECK_OUT
            and recs[-1].source != AttendanceRecord.SOURCE_AUTO
            and _early_minutes(recs[-1]) > 0
            else ""
        ),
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
    # The month is read after its days are settled: a day left open is closed before the
    # table counts it.
    close_stale_days(first, last, employee=employee)
    start, end = day_bounds(first)
    _, end = day_bounds(last)

    recs = list(
        AttendanceRecord.objects.filter(
            employee=employee, recorded_at__gte=start, recorded_at__lt=end, voided=False
        ).order_by("recorded_at", "id")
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
    reminders = [text for text in (break_reminder(detail, payload),
                                   _checkout_reminder(detail, payload)) if text]
    return {
        "detail": detail,
        "shift": shift_label(payload),
        "break_window": break_label(payload),
        "next_step": _next_step(detail, payload),
        "reminder": " ".join(reminders) or None,
        "punches": punch_rows(employee, today),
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
    """What the person's next punch is likely to be, said plainly."""
    if not payload["working_day"]:
        return "Today is a rest day. There is nothing to punch."
    if detail["records"] == 0:
        return "Your next punch is your check-in."
    if detail["on_break"]:
        return "Your next punch ends your break."
    if detail["check_out"]:
        return "Your day is complete. Nothing more to punch today."
    if not detail["break_start"]:
        return "Your next punch is your break, or your check-out when you leave."
    return "Your next punch is your check-out."


def _clock(value):
    """HH:MM for a time, or an empty string when there is none."""
    return value.strftime("%H:%M") if value else ""


def approved_leave(employee, day=None):
    """The early-leave request the owner said yes to for this day, if there is one."""
    day = day or timezone.localdate()
    start, end = day_bounds(day)
    return FixRequest.objects.filter(
        employee=employee, kind=FixRequest.EARLY_LEAVE, status=FixRequest.APPROVED,
        requested_at__gte=start, requested_at__lt=end,
    ).order_by("-requested_at").first()


def pending_leave(employee, day=None):
    day = day or timezone.localdate()
    start, end = day_bounds(day)
    return FixRequest.objects.filter(
        employee=employee, kind=FixRequest.EARLY_LEAVE, status=FixRequest.PENDING,
        requested_at__gte=start, requested_at__lt=end,
    ).order_by("-requested_at").first()


def _early_minutes(record):
    """How long before the shift end a check-out landed. Zero when it was not early."""
    if record.kind != AttendanceRecord.CHECK_OUT or not record.shift_end:
        return 0
    local = timezone.localtime(record.recorded_at)
    ends = _aware(local.date(), record.shift_end)
    return max(0, _minutes_between(record.recorded_at, ends))


def request_early_leave(employee, leave_at, reason, note=""):
    """Ask the owner to leave early. Nothing about the day changes here."""
    if reason not in dict(FixRequest.LEAVE_REASONS):
        return None, "Pick a reason."
    clock = None
    if isinstance(leave_at, str) and leave_at.strip():
        try:
            clock = dt.datetime.strptime(leave_at.strip(), "%H:%M").time()
        except ValueError:
            return None, "That time is not HH:MM."
    if clock is None:
        return None, "Pick the time you need to leave."
    if pending_leave(employee) is not None:
        return None, "You already asked to leave early today. The owner has not answered yet."
    fix = FixRequest.objects.create(
        employee=employee, kind=FixRequest.EARLY_LEAVE, reason=reason,
        note=(note or "")[:200], leave_at=clock,
    )
    return fix, None


def day_hours(employee, day=None):
    """The hours in force on this day: the ones the day's first punch was recorded under.

    A punch carries its shift, break window and grace, so a day keeps the hours it started
    with even after the schedule is edited. Before the first punch nothing is frozen yet,
    so the saved schedule is used.

    The card prints these hours and the guide decides from them, and both read them from
    here on purpose: a page that says one break window while the button follows another is
    a page that lies about the only thing it is there to do.
    """
    day = day or timezone.localdate()
    payload = schedule_payload(day)
    recs = day_records(employee, day)
    if not recs:
        return payload
    first = recs[0]
    return {
        "working_day": payload.get("working_day", True),
        "shift_start": first.shift_start,
        "shift_end": first.shift_end,
        "break_start": first.break_start,
        "break_end": first.break_end,
        "grace_minutes": first.grace_minutes,
    }


def day_guide(employee, day=None):
    """The whole employee page in one payload: what to show big, what to say, what to offer.

    The page is one card: a big number, one sentence, one button. Everything else here is
    the small print around it. Nothing in this function writes a record.
    """
    day = day or timezone.localdate()
    # The card is the first thing the person opens in the evening, so the day it shows is
    # closed here when its grace has run out rather than waiting for a punch that is not
    # coming. Nothing about the day changes on screen: it is read once and shown once.
    close_stale_days(day, employee=employee)
    now = timezone.localtime()
    hours = day_hours(employee, day)
    recs = day_records(employee, day)
    state = punch_state(employee, day)
    facts = _day_facts(recs, timezone.now(), day == now.date(), hours.get("shift_end"))
    primary = _punch_primary(state, hours, now)
    leave = approved_leave(employee, day)
    waiting = pending_leave(employee, day)
    reminder = None
    countdown = None

    # The break countdown runs from the tap, never from the clock.
    if state["on_break"]:
        length = break_minutes(hours)
        started = timezone.localtime(state["open_break"].recorded_at)
        ends = started + dt.timedelta(minutes=length)
        left = int((ends - now).total_seconds())
        countdown = {
            "ends_at": ends.strftime("%H:%M"),
            "seconds_left": max(0, left),
            "total_seconds": length * 60,
        }
        # The sentence and the countdown have to agree at every moment: with minutes still
        # on the clock the break is ending, not ended, so only a spent break is "over".
        if left <= 0:
            reminder = {
                "kind": "break_over",
                "text": "Your break is over. End it when you are back.",
                "action": {"kind": AttendanceRecord.BREAK_END, "label": "End break"},
            }
        elif left <= BREAK_REMINDER_MINUTES * 60:
            # Rounded down on purpose: the card never tells him more time than he has left.
            minutes_left = max(1, left // 60)
            reminder = {
                "kind": "break_ending",
                "text": (f"Your break ends in {minutes_left} "
                         f"{'minute' if minutes_left == 1 else 'minutes'}."),
                "action": {"kind": AttendanceRecord.BREAK_END, "label": "End break"},
            }
    elif state["checked_in"] and not state["break_taken"] and hours.get("break_start"):
        window_start = _aware(day, hours["break_start"])
        window_end = _aware(day, hours["break_end"]) if hours.get("break_end") else window_start
        seconds_to_window = (window_start - now).total_seconds()
        if 0 < seconds_to_window <= BREAK_REMINDER_MINUTES * 60:
            reminder = {
                "kind": "break_soon",
                "text": f"Your break window opens in {BREAK_REMINDER_MINUTES} minutes",
                "detail": break_label(hours),
                "action": {"kind": AttendanceRecord.BREAK_START, "label": "Start break"},
            }
        elif window_start <= now <= window_end:
            reminder = {
                "kind": "break_open",
                "text": "Your break window is open",
                "detail": break_label(hours),
                "action": {"kind": AttendanceRecord.BREAK_START, "label": "Start break"},
            }

    if reminder is None and state["checked_in"] and hours.get("shift_end"):
        ends = _aware(day, hours["shift_end"])
        seconds_to_end = (ends - now).total_seconds()
        if 0 < seconds_to_end <= SHIFT_END_REMINDER_MINUTES * 60:
            reminder = {
                "kind": "shift_ending",
                "text": f"Your shift ends in {SHIFT_END_REMINDER_MINUTES} minutes",
                "detail": _fmt_time(hours["shift_end"]),
            }
            # Checking out is the one thing left to do, so it is the big button while the
            # nudge is up. On a break the end-break button stays the big one.
            if not state["on_break"]:
                reminder["action"] = {"kind": AttendanceRecord.CHECK_OUT, "label": "Check out"}
        elif seconds_to_end <= 0 and not state["done"]:
            reminder = {
                "kind": "shift_over",
                "text": f"Your shift ended at {_fmt_time(hours['shift_end'])}. Check out when you are ready.",
                "detail": "",
            }

    # The reminder's action becomes the big button while it is up, so there is only ever
    # one primary on the page.
    if reminder and reminder.get("action"):
        primary = reminder["action"]["kind"]
    # Everything that could apply is still on the page beside the big one, so a punch that
    # is not due yet is never a button the person cannot find.
    secondary = _punch_secondary(state, hours, primary)

    if state["done"]:
        if state["check_out"].source == AttendanceRecord.SOURCE_AUTO:
            # The day did not end with a punch of the person's own, so the card says what
            # happened and points at the fix that is still open to them.
            big = {"value": _fmt(state["check_out"].recorded_at), "label": "Closed automatically"}
            line = "You did not check out"
            say = (f"Your day was closed automatically at {_fmt(state['check_out'].recorded_at)}, "
                   "the end of your shift, because it was never checked out. If that is "
                   "wrong, ask the owner to fix it.")
        else:
            big = {"value": _fmt(state["check_out"].recorded_at), "label": "Checked out"}
            early = _early_minutes(state["check_out"])
            line = (f"You checked out {_duration(early * 60)} early" if early > 0
                    else "You checked out on time")
            say = f"{_duration(facts['net_seconds'])} worked today. Nothing left to record."
    elif countdown:
        minutes_left = countdown["seconds_left"] // 60
        # With nothing left on the clock the caption must not still be counting down.
        caption = (f"left of your {break_minutes(hours)}-minute break"
                   if countdown["seconds_left"] > 0
                   else f"your {break_minutes(hours)}-minute break is finished")
        big = {"value": f"{countdown['seconds_left'] // 60:02d}:{countdown['seconds_left'] % 60:02d}",
               "label": caption}
        line = f"Your break ends at {countdown['ends_at']}"
        if countdown["seconds_left"] > 0:
            say = (f"You are on break until {countdown['ends_at']}. "
                   "Take the full break if you need it.")
        else:
            # The break has run past its own length: the sentence moves to the past with it.
            say = f"Your break ended at {countdown['ends_at']}."
    elif state["checked_in"]:
        big = {"value": now.strftime("%H:%M"), "label": f"You are checked in. {_duration(facts['net_seconds'])} so far."}
        line = f"Break window {break_label(hours) or 'not set'}"
        # One break a day: once it is spent the window cannot start anything, so the card
        # says so in the same words the server would refuse him with. The window chip stays
        # on screen, so without this line the page advertises a break he cannot take.
        say = ""
        short = [(start, end) for start, end in state["breaks"]
                 if end is not None and _break_length(start, end) < MIN_BREAK_MINUTES]
        if short:
            # Too short to be a break: it does not count and the time counts as work, so
            # the card says what happened instead of dropping it.
            start, end = short[-1]
            say = (f"Your break at {_fmt(start.recorded_at)} lasted "
                   f"{_break_length(start, end)} minutes, under the {MIN_BREAK_MINUTES}-minute "
                   "minimum, so it does not count.")
        elif state["open_break"] is not None:
            # Started and never ended: the hours count in full because there is no length
            # to take off, so the card has to say why instead of staying silent.
            say = (f"Your break started at {_fmt(state['open_break'].recorded_at)} and was "
                   "never ended, so it is not counted in your hours.")
        elif state["break_taken"] and in_break_window(now, hours):
            # A break does not close the window: a second one is allowed, and the card says
            # what the day has cost so far instead of claiming the break is spent.
            say = (f"Break taken so far: {state['break_minutes']} min. The "
                   f"{break_label(hours)} window is open if you need another.")
    else:
        start_clock = hours.get("shift_start")
        line = ""
        say = "You have not checked in yet."
        if hours.get("working_day") is False:
            # A rest day records nothing, so the card says that and offers no button.
            label = "Rest day"
            line = "Today is a rest day"
            say = "There is nothing to punch today."
        elif not start_clock:
            label = "Not checked in yet"
        elif now.time() >= start_clock:
            # The start has passed, so the sentence moves to the past with it.
            label = f"Your shift started at {_fmt_time(start_clock)}"
        else:
            label = f"Your shift starts at {_fmt_time(start_clock)}"
        big = {"value": now.strftime("%H:%M"), "label": label}

    links = []
    if recs:
        links.append({"action": "fix", "label": "Fix a punch"})
    if state["checked_in"] and not state["done"] and not waiting:
        links.append({"action": "leave", "label": "Ask to leave early"})

    facts_row = []
    # The hours that were in force when the day started, not the ones saved since.
    if hours.get("shift_start"):
        facts_row.append({"k": "Shift", "v": shift_label(hours)})
    if hours.get("break_start"):
        facts_row.append({"k": "Break window", "v": break_label(hours)})
    if state["check_in"]:
        facts_row.append({"k": "In", "v": _fmt(state["check_in"].recorded_at)})
    if state["break_start"] and state["break_counts"]:
        # A break that was started and never ended still happened. The end reads "not
        # ended" rather than a time: there is no end on the record, and a time would read
        # as a break that is still running. Every break that counts is listed, in order.
        counted_breaks = [(start, end) for start, end in state["breaks"]
                          if _break_length(start, end) is None
                          or _break_length(start, end) >= MIN_BREAK_MINUTES]
        facts_row.append({"k": "Break", "v": ", ".join(
            f"{_fmt(start.recorded_at)} - "
            + (_fmt(end.recorded_at) if end is not None else "not ended")
            for start, end in counted_breaks)})
        if len(counted_breaks) > 1 and state["break_minutes"] is not None:
            facts_row.append({"k": "Break total", "v": f"{state['break_minutes']} min"})
    if state["check_out"]:
        facts_row.append({"k": "Out", "v": _fmt(state["check_out"].recorded_at)})

    banner = None
    if leave is not None:
        banner = {"kind": "ok",
                  "text": f"Leaving at {_fmt_time(leave.leave_at)} was approved"}
    elif waiting is not None:
        banner = {"kind": "muted",
                  "text": f"Waiting for the owner to answer your request to leave at {_fmt_time(waiting.leave_at)}"}

    return {
        "state": ("done" if state["done"] else "break" if state["on_break"]
                  else "in" if state["checked_in"] else "idle"),
        "date_label": date_label(day),
        "big": big,
        "line": line,
        "say": say,
        "primary": ({"kind": primary, "label": PUNCH_LABELS[primary]} if primary else None),
        "secondary": [{"kind": kind, "label": PUNCH_LABELS[kind]} for kind in secondary],
        "links": links,
        "facts": facts_row,
        "reminder": reminder,
        "countdown": countdown,
        "banner": banner,
        "leave": ({"status": leave.status, "at": _fmt_time(leave.leave_at)} if leave else None),
        "shift_end_24": _fmt_time(hours.get("shift_end")) if hours.get("shift_end") else "",
        "break_minutes": break_minutes(hours),
        "shift": shift_label(hours),
        "break_window": break_label(hours),
        "punches": punch_rows(employee, day),
        "left_early_minutes": (_early_minutes(state["check_out"]) if state["done"] else 0),
    }


def punch_rows(employee, day=None):
    """Every punch of the day, in order, with what it meant and any fix on it."""
    day = day or timezone.localdate()
    recs = day_records(employee, day, include_voided=True)
    pending = {
        fix.punch_id: fix
        for fix in FixRequest.objects.filter(employee=employee, punch__in=recs,
                                             status=FixRequest.PENDING)
    }
    approved = {
        fix.punch_id: fix
        for fix in FixRequest.objects.filter(employee=employee, punch__in=recs,
                                             status=FixRequest.APPROVED)
    }
    rows = []
    for record in recs:
        local = timezone.localtime(record.recorded_at)
        meta = ""
        if record.kind == AttendanceRecord.CHECK_IN:
            if record.is_late:
                meta = f"Late by {record.late_minutes} min"
            else:
                meta = "On time"
            if record.shift_start and record.shift_end:
                meta += f" · shift {_fmt_time(record.shift_start)} - {_fmt_time(record.shift_end)}"
        elif record.kind == AttendanceRecord.BREAK_START:
            window_end = record.break_end
            if window_end and local.time() > window_end:
                over = _minutes_between(
                    _aware(local.date(), window_end), record.recorded_at
                )
                meta = f"{over} minutes after the break window closed"
            elif record.break_start and local.time() < record.break_start:
                early = _minutes_between(
                    record.recorded_at, _aware(local.date(), record.break_start)
                )
                meta = f"{early} minutes before the break window opened"
            else:
                meta = "Inside the break window"
        elif record.kind == AttendanceRecord.BREAK_END:
            started = AttendanceRecord.objects.filter(
                employee=employee, kind=AttendanceRecord.BREAK_START,
                recorded_at__lt=record.recorded_at, voided=False,
            ).order_by("-recorded_at").first()
            if started is not None:
                meta = f"Break lasted {_minutes_between(started.recorded_at, record.recorded_at)} min"
            else:
                meta = "Break ended"
        else:
            if record.source == AttendanceRecord.SOURCE_AUTO:
                meta = "The app closed the day here: no check-out was recorded"
            else:
                state = punch_state(employee, local.date())
                facts = _day_facts(state["records"], timezone.now(), False, record.shift_end)
                meta = f"Day {_duration(facts['net_seconds'])}"
        fix = pending.get(record.id)
        done = approved.get(record.id)
        rows.append({
            "id": record.id,
            "kind": record.kind,
            "label": ("Closed automatically" if record.source == AttendanceRecord.SOURCE_AUTO
                      else PUNCH_VERBS[record.kind]),
            "time": local.strftime("%H:%M"),
            "meta": meta,
            "voided": record.voided,
            "source": record.source,
            "fix_status": (FixRequest.PENDING if fix else
                           (FixRequest.APPROVED if done else None)),
            "fix_id": fix.id if fix else (done.id if done else None),
        })
    return rows


def fix_reason_label(reason):
    labels = dict(FixRequest.REASONS)
    labels.update(dict(FixRequest.LEAVE_REASONS))
    return labels.get(reason, reason)


def request_fix(employee, punch_id, reason, note=""):
    """Ask the owner to correct one punch. Nothing is changed here."""
    if reason not in dict(FixRequest.REASONS):
        return None, "That reason is not one we know."
    punch = AttendanceRecord.objects.filter(
        id=punch_id, employee=employee, voided=False
    ).first()
    if punch is None:
        return None, "That punch is not on your day."
    if FixRequest.objects.filter(punch=punch, status=FixRequest.PENDING).exists():
        return None, "A fix for that punch is already waiting for the owner."
    fix = FixRequest.objects.create(
        employee=employee, punch=punch, reason=reason, note=(note or "")[:200]
    )
    return fix, None


def fix_request_rows(pending_only=False, answered_only=False, kind=FixRequest.FIX):
    """The owner's list of asked-for corrections, newest first."""
    qs = FixRequest.objects.select_related("employee", "punch").order_by("-requested_at")
    if kind:
        qs = qs.filter(kind=kind)
    if pending_only:
        qs = qs.filter(status=FixRequest.PENDING)
    if answered_only:
        qs = qs.exclude(status=FixRequest.PENDING)
    rows = []
    for fix in qs:
        # An early-leave request points at no punch: it asks about a time, not a record.
        if fix.punch_id:
            local = timezone.localtime(fix.punch.recorded_at)
            punch_time = local.strftime("%H:%M")
            punch_day = date_label(local.date())
            punch_kind = PUNCH_VERBS[fix.punch.kind]
        else:
            local = timezone.localtime(fix.requested_at)
            punch_time = _fmt_time(fix.leave_at) if fix.leave_at else ""
            punch_day = date_label(local.date())
            punch_kind = "Leaving early"
        rows.append({
            "id": fix.id,
            "kind": fix.kind,
            "employee": fix.employee.name,
            "initials": _initials(fix.employee.name),
            "punch_time": punch_time,
            "punch_day": punch_day,
            "punch_kind": punch_kind,
            "leave_at": _fmt_time(fix.leave_at) if fix.leave_at else "",
            "reason": fix.reason,
            "reason_label": fix_reason_label(fix.reason),
            "note": fix.note,
            "status": fix.status,
            "status_label": dict(FixRequest.STATUSES).get(fix.status, fix.status),
            "asked": _fmt(fix.requested_at),
            "decided": _fmt(fix.decided_at) if fix.decided_at else "",
            "decided_by": fix.decided_by,
            "fixed_kind": fix.fixed_kind,
            "fixed_time": _fmt_time(fix.fixed_time) if fix.fixed_time else "",
        })
    return rows


def decide_fix(fix_id, approve, decided_by="owner", fixed_kind="", fixed_time=None):
    """Approve or reject one asked-for correction.

    Approving never edits or deletes the original punch: it writes a correction that
    points back at it, and the original stays on the record, marked as replaced.
    """
    fix = FixRequest.objects.select_related("punch", "employee").filter(id=fix_id).first()
    if fix is None:
        return None, "That request is not there any more."
    if fix.status != FixRequest.PENDING:
        return None, "That request was already answered."
    now = timezone.now()
    if not approve:
        fix.status = FixRequest.REJECTED
        fix.decided_at = now
        fix.decided_by = decided_by
        fix.save(update_fields=["status", "decided_at", "decided_by"])
        return fix, None

    if fix.kind == FixRequest.EARLY_LEAVE:
        # Nothing is written to the punches: the person still checks out at the kiosk.
        # The yes is what lets the check-out pass without the 30-minute question.
        fix.status = FixRequest.APPROVED
        fix.decided_at = now
        fix.decided_by = decided_by
        fix.save(update_fields=["status", "decided_at", "decided_by"])
        return fix, None

    punch = fix.punch
    if punch is None:
        return None, "That request is not linked to a punch."
    if punch.voided:
        return None, "That punch was already replaced by an approved fix."
    correction = None
    if fix.reason == FixRequest.NOT_MINE:
        punch.voided = True
        punch.save(update_fields=["voided"])
    else:
        kind = fixed_kind if fixed_kind in PUNCH_LABELS else punch.kind
        if fix.reason == FixRequest.WRONG_TYPE and kind == punch.kind:
            kind = (AttendanceRecord.BREAK_START
                    if punch.kind == AttendanceRecord.CHECK_OUT else AttendanceRecord.CHECK_IN)
        when = punch.recorded_at
        if fix.reason == FixRequest.WRONG_TIME and fixed_time:
            local_day = timezone.localtime(punch.recorded_at).date()
            when = timezone.make_aware(dt.datetime.combine(local_day, fixed_time))
        correction = AttendanceRecord.objects.create(
            employee=punch.employee,
            kind=kind,
            recorded_at=when,
            score=punch.score,
            source=AttendanceRecord.SOURCE_FIX,
            corrects=punch,
            shift_start=punch.shift_start,
            shift_end=punch.shift_end,
            break_start=punch.break_start,
            break_end=punch.break_end,
            grace_minutes=punch.grace_minutes,
        )
        punch.voided = True
        punch.save(update_fields=["voided"])
    fix.status = FixRequest.APPROVED
    fix.decided_at = now
    fix.decided_by = decided_by
    fix.correction = correction
    if correction is not None:
        fix.fixed_kind = correction.kind
        fix.fixed_time = timezone.localtime(correction.recorded_at).time()
    fix.save(update_fields=["status", "decided_at", "decided_by", "correction",
                            "fixed_kind", "fixed_time"])
    return fix, None


def break_reminder(detail, payload):
    """The nudge about the break window. A reminder only: it never changes a punch."""
    if not payload or not payload.get("working_day"):
        return None
    if not detail.get("check_in") or detail.get("check_out") or detail.get("break_start"):
        return None
    if not payload.get("break_start") or not payload.get("break_end"):
        return None
    now = timezone.localtime()
    window_end = dt.datetime.combine(now.date(), payload["break_end"])
    if now.replace(tzinfo=None) < window_end:
        return None
    return (f"Your break window closed at {_fmt_time(payload['break_end'])} and you have not "
            "taken a break. Start it when you can, or check out if you are leaving.")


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
        flag_unfinished(start + dt.timedelta(days=offset))
    # One pass for the whole week: a day left open is closed before the week reads it.
    close_stale_days(start, end, employee=employee)
    first_bound, _ = day_bounds(start)
    _, last_bound = day_bounds(end)

    records = list(
        AttendanceRecord.objects.filter(
            employee=employee, recorded_at__gte=first_bound, recorded_at__lt=last_bound,
            voided=False,
        ).order_by("recorded_at", "id")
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
        flag_unfinished(start + dt.timedelta(days=offset))
    # The owner's week reads the same closed days the dashboard does.
    close_stale_days(start, end)
    first_bound, _ = day_bounds(start)
    _, last_bound = day_bounds(end)
    now = timezone.now()

    records = list(
        AttendanceRecord.objects.filter(
            recorded_at__gte=first_bound, recorded_at__lt=last_bound, voided=False,
        ).order_by("recorded_at", "id")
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
