from django.contrib.auth.hashers import check_password, make_password
from django.db import models


class Employee(models.Model):
    name = models.CharField(max_length=120)
    active = models.BooleanField(default=True)
    # Deleting an employee removes the account and its access. The row stays so the
    # attendance history it owns keeps its name and stays readable.
    deleted_at = models.DateTimeField(null=True, blank=True)
    embedding = models.BinaryField(null=True, blank=True)  # written by face-service
    # The face the embedding was taken from, as a data URL, so the owner can see which
    # face the door is comparing people against.
    photo = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    # Employee sign-in. The owner account stays in the environment, not in this table,
    # so these two fields are only for the people who scan at the door.
    username = models.CharField(max_length=60, unique=True, null=True, blank=True)
    password = models.CharField(max_length=128, blank=True)  # Django hash, never the text

    class Meta:
        db_table = "employees"

    def __str__(self):
        return self.name

    def set_password(self, raw):
        self.password = make_password(raw)

    def check_password(self, raw):
        return bool(self.password) and check_password(raw, self.password)


class Schedule(models.Model):
    """The single weekly schedule every employee follows, one row per weekday.

    Edits apply immediately: a scan reads the row for its own weekday at scan time and
    copies those hours onto the record, so a later edit never rewrites an old day.
    """

    WEEKDAYS = [
        (0, "Monday"), (1, "Tuesday"), (2, "Wednesday"), (3, "Thursday"),
        (4, "Friday"), (5, "Saturday"), (6, "Sunday"),
    ]

    weekday = models.PositiveSmallIntegerField(unique=True, choices=WEEKDAYS)
    working_day = models.BooleanField(default=True)
    shift_start = models.TimeField()
    shift_end = models.TimeField()
    break_start = models.TimeField(null=True, blank=True)
    break_end = models.TimeField(null=True, blank=True)
    # Five minutes is the default grace before a day counts as late.
    grace_minutes = models.PositiveSmallIntegerField(default=5)

    class Meta:
        db_table = "schedule"
        ordering = ["weekday"]

    def __str__(self):
        return f"{self.get_weekday_display()}: {self.shift_start}-{self.shift_end}"

    @property
    def has_break(self):
        return bool(self.break_start and self.break_end)

    def net_minutes(self):
        """Shift length minus the break, in minutes."""
        start = self.shift_start.hour * 60 + self.shift_start.minute
        end = self.shift_end.hour * 60 + self.shift_end.minute
        total = max(0, end - start)
        if self.has_break:
            b_start = self.break_start.hour * 60 + self.break_start.minute
            b_end = self.break_end.hour * 60 + self.break_end.minute
            total -= max(0, b_end - b_start)
        return total


class AttendanceRecord(models.Model):
    # What a manager has to look at on a day that did not follow the rules.
    FLAG_BREAK_LONG = "break_long"
    FLAG_BREAK_NOT_ENDED = "break_not_ended"
    FLAG_NO_CHECK_OUT = "no_check_out"
    FLAG_AUTO_CHECK_OUT = "auto_check_out"
    FLAG_CHOICES = [
        (FLAG_BREAK_LONG, "Break ran past the window"),
        (FLAG_BREAK_NOT_ENDED, "Break was never ended"),
        (FLAG_NO_CHECK_OUT, "No check-out"),
        (FLAG_AUTO_CHECK_OUT, "Closed automatically"),
    ]

    CHECK_IN = "check_in"
    CHECK_OUT = "check_out"
    BREAK_START = "break_start"
    BREAK_END = "break_end"
    KINDS = [
        (CHECK_IN, "Check-in"),
        (BREAK_START, "Break start"),
        (BREAK_END, "Break end"),
        (CHECK_OUT, "Check-out"),
    ]
    # The kinds that mean "this person is on the premises right now".
    INSIDE_KINDS = (CHECK_IN, BREAK_END)

    # Who said this punch was a check-in and not a break. The kiosk and the employee's
    # own page both ask the person; a fix is written by the owner's approval. The one punch
    # the app writes by itself is the check-out it places on a day nobody ended, and it
    # says so here so the day can never read as a punch of the person's own.
    SOURCE_KIOSK = "kiosk"
    SOURCE_ME = "me"
    SOURCE_FIX = "fix"
    SOURCE_AUTO = "auto"
    SOURCES = [
        (SOURCE_KIOSK, "Kiosk"),
        (SOURCE_ME, "My attendance"),
        (SOURCE_FIX, "Approved fix"),
        (SOURCE_AUTO, "Closed automatically"),
    ]

    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="records")
    # The kind is never worked out from the clock: the person picks it and it is stored.
    kind = models.CharField(max_length=12, choices=KINDS)
    recorded_at = models.DateTimeField(db_index=True)
    score = models.FloatField()
    is_late = models.BooleanField(default=False)
    late_minutes = models.PositiveSmallIntegerField(default=0)
    source = models.CharField(max_length=8, choices=SOURCES, default=SOURCE_KIOSK)
    # A punch the owner replaced through an approved fix keeps its row: it is marked void
    # so it stops counting, and the correction points back at it.
    voided = models.BooleanField(default=False)
    corrects = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="corrections"
    )

    # The schedule in force at scan time. An old day keeps the hours it was measured
    # against even after the schedule is edited.
    shift_start = models.TimeField(null=True, blank=True)
    shift_end = models.TimeField(null=True, blank=True)
    break_start = models.TimeField(null=True, blank=True)
    break_end = models.TimeField(null=True, blank=True)
    # Five minutes is the default grace before a day counts as late.
    grace_minutes = models.PositiveSmallIntegerField(default=5)

    # Set when the day broke one of the scan rules, so the dashboard can show it.
    flag = models.CharField(max_length=24, blank=True, default="", choices=FLAG_CHOICES)
    # How far past the rule the day went, in minutes: the long break's overrun, or the
    # time a check-out nobody made was placed at.
    flag_minutes = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = "attendance_records"
        ordering = ["recorded_at"]
        indexes = [models.Index(fields=["employee", "recorded_at"], name="attendance_emp_time_idx")]


class FixRequest(models.Model):
    """An employee asking the owner to correct one of their punches.

    Nothing is rewritten when it is asked for: the owner decides, and approving writes a
    correction that points back at the original punch, which stays visible.
    """

    NOT_MINE = "not_mine"
    WRONG_TIME = "wrong_time"
    WRONG_TYPE = "wrong_type"
    # The four an early-leave request can give. One table, two kinds of question: both
    # are "the employee asks, the owner answers", so both live here.
    DOCTOR = "doctor"
    FAMILY = "family"
    PERSONAL = "personal"
    OTHER = "other"
    REASONS = [
        (NOT_MINE, "It should not be here"),
        (WRONG_TIME, "The time is wrong"),
        (WRONG_TYPE, "It should be a break"),
    ]
    LEAVE_REASONS = [
        (DOCTOR, "Doctor"),
        (FAMILY, "Family"),
        (PERSONAL, "Personal"),
        (OTHER, "Other"),
    ]

    FIX = "fix"
    EARLY_LEAVE = "early_leave"
    KINDS = [
        (FIX, "Fix a punch"),
        (EARLY_LEAVE, "Leave early"),
    ]

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    STATUSES = [
        (PENDING, "Pending"),
        (APPROVED, "Approved"),
        (REJECTED, "Rejected"),
    ]

    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="fix_requests")
    kind = models.CharField(max_length=12, choices=KINDS, default=FIX, db_index=True)
    # An early-leave request has no punch yet: the punch happens at the kiosk later.
    punch = models.ForeignKey(
        AttendanceRecord, null=True, blank=True, on_delete=models.PROTECT,
        related_name="fix_requests",
    )
    reason = models.CharField(max_length=12, choices=REASONS + LEAVE_REASONS)
    # The time the person asks to leave at, for an early-leave request.
    leave_at = models.TimeField(null=True, blank=True)
    note = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default=PENDING)
    requested_at = models.DateTimeField(auto_now_add=True, db_index=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.CharField(max_length=120, blank=True)
    # What the owner decided to write instead: a new kind, a new clock time, or both.
    fixed_kind = models.CharField(max_length=12, blank=True, default="", choices=AttendanceRecord.KINDS)
    fixed_time = models.TimeField(null=True, blank=True)
    correction = models.ForeignKey(
        AttendanceRecord, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="fix_approvals",
    )

    class Meta:
        db_table = "fix_requests"
        ordering = ["-requested_at"]
        indexes = [models.Index(fields=["status", "requested_at"], name="fix_status_time_idx")]

    def __str__(self):
        return f"{self.employee.name} {self.kind} {self.punch_id or ''} ({self.reason}, {self.status})"


class AuditLog(models.Model):
    at = models.DateTimeField(auto_now_add=True, db_index=True)
    action = models.CharField(max_length=40)  # verify_match, verify_no_match, enroll, ...
    employee = models.ForeignKey(Employee, null=True, blank=True, on_delete=models.SET_NULL)
    detail = models.TextField(blank=True)
    ip = models.CharField(max_length=64, blank=True)

    class Meta:
        db_table = "audit_log"
        ordering = ["-at"]


class LeaveRequest(models.Model):
    """A day off, asked for by the employee and decided by the owner.

    An approved request is a fact about that day: it is never counted absent, with or
    without a scan.
    """

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    # Withdrawn is the employee's own undo of a request nobody has answered yet. It is a
    # state, not a delete, so the owner's record still shows that the day was asked for.
    WITHDRAWN = "withdrawn"
    STATUSES = [
        (PENDING, "Pending"),
        (APPROVED, "Approved"),
        (REJECTED, "Rejected"),
        (WITHDRAWN, "Withdrawn"),
    ]

    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="leave_requests")
    day = models.DateField()
    note = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default=PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "leave_requests"
        ordering = ["day"]
        constraints = [
            models.UniqueConstraint(fields=["employee", "day"], name="leave_emp_day_uniq"),
        ]
        indexes = [models.Index(fields=["day", "status"], name="leave_day_status_idx")]

    def __str__(self):
        return f"{self.employee.name} {self.day} ({self.status})"
