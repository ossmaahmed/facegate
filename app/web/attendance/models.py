from django.db import models


class Employee(models.Model):
    name = models.CharField(max_length=120)
    active = models.BooleanField(default=True)
    embedding = models.BinaryField(null=True, blank=True)  # written by face-service
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "employees"

    def __str__(self):
        return self.name


class AttendanceRecord(models.Model):
    CHECK_IN = "check_in"
    CHECK_OUT = "check_out"
    KINDS = [(CHECK_IN, "Check-in"), (CHECK_OUT, "Check-out")]

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="records")
    kind = models.CharField(max_length=10, choices=KINDS)
    recorded_at = models.DateTimeField(db_index=True)
    score = models.FloatField()
    is_late = models.BooleanField(default=False)

    class Meta:
        db_table = "attendance_records"
        ordering = ["recorded_at"]


class AuditLog(models.Model):
    at = models.DateTimeField(auto_now_add=True, db_index=True)
    action = models.CharField(max_length=40)  # verify_match, verify_no_match, verify_error, enroll, ...
    employee = models.ForeignKey(Employee, null=True, blank=True, on_delete=models.SET_NULL)
    detail = models.TextField(blank=True)
    ip = models.CharField(max_length=64, blank=True)

    class Meta:
        db_table = "audit_log"
        ordering = ["-at"]
