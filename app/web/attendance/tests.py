"""Behaviour tests for the attendance flow.

Run inside the stack with `make test`, or locally with any Django settings module:
    python manage.py test attendance
"""
import datetime as dt
import json
from unittest import mock

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from attendance import face_client
from attendance.models import AttendanceRecord, Employee


def post_json(client, url, payload, **extra):
    token = client.cookies.get("csrftoken")
    headers = {"HTTP_X_CSRFTOKEN": token.value if token else ""}
    headers.update(extra)
    return client.post(url, data=json.dumps(payload), content_type="application/json", **headers)


class LoginTests(TestCase):
    def test_login_page_renders(self):
        response = self.client.get("/admin/login")
        self.assertEqual(response.status_code, 200)
        self.assertIn("csrftoken", response.cookies)

    def test_wrong_password_is_rejected(self):
        response = self.client.post("/admin/login", {"username": "admin", "password": "nope"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Wrong username or password.")

    def test_correct_password_signs_in(self):
        response = self.client.post("/admin/login", {"username": "admin", "password": "test-pass"})
        self.assertRedirects(response, "/admin", fetch_redirect_response=False)

    def test_admin_page_requires_login(self):
        response = self.client.get("/admin")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login", response["Location"])

    def test_trailing_slash_on_admin_does_not_404(self):
        """The dashboard used to be reachable only at /admin, so /admin/ returned 404."""
        self.client.post("/admin/login", {"username": "admin", "password": "test-pass"})
        self.assertEqual(self.client.get("/admin/").status_code, 200)

    def test_trusted_origin_can_post_the_login_form(self):
        """Regression: an untrusted Origin made the login POST fail with a CSRF 403."""
        client = Client(enforce_csrf_checks=True, HTTP_HOST="localhost:8080")
        token = client.get("/admin/login").cookies["csrftoken"].value
        response = client.post(
            "/admin/login",
            {"username": "admin", "password": "test-pass", "csrfmiddlewaretoken": token},
            HTTP_ORIGIN="http://127.0.0.1:8080",
        )
        self.assertEqual(response.status_code, 302)


class EnrollTests(TestCase):
    def setUp(self):
        self.client.post("/admin/login", {"username": "admin", "password": "test-pass"})

    def test_enroll_requires_login(self):
        response = post_json(Client(), "/api/enroll", {"name": "Sara", "image_b64": "AAAA"})
        self.assertEqual(response.status_code, 401)

    def test_enroll_rejects_missing_name(self):
        response = post_json(self.client, "/api/enroll", {"name": "  ", "image_b64": "AAAA"})
        self.assertEqual(response.status_code, 400)

    @mock.patch("attendance.views.face_client.enroll")
    def test_enroll_creates_employee(self, enroll):
        enroll.return_value = {"ok": True}
        response = post_json(self.client, "/api/enroll", {"name": "Sara Hassan", "image_b64": "AAAA"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Employee.objects.filter(name="Sara Hassan").count(), 1)

    @mock.patch("attendance.views.face_client.enroll")
    def test_enroll_without_a_face_rolls_back(self, enroll):
        enroll.side_effect = face_client.FaceServiceError("no_face", status=422)
        response = post_json(self.client, "/api/enroll", {"name": "Ghost", "image_b64": "AAAA"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(Employee.objects.count(), 0)

    @override_settings(MAX_IMAGE_B64_BYTES=64)
    def test_oversized_image_is_rejected_by_the_view(self):
        response = post_json(self.client, "/api/enroll", {"name": "Sara", "image_b64": "A" * 200})
        self.assertEqual(response.status_code, 400)


class VerifyTests(TestCase):
    def setUp(self):
        self.employee = Employee.objects.create(name="Sara Hassan", embedding=b"\x00" * 8)

    def verify(self, result):
        with mock.patch("attendance.views.face_client.verify", return_value=result):
            return post_json(self.client, "/api/verify", {"image_b64": "AAAA"})

    def test_no_employees_enrolled(self):
        Employee.objects.all().delete()
        response = self.verify({"match": False, "reason": "no_employees", "score": 0.0})
        self.assertEqual(response.json()["reason"], "no_employees")

    def test_no_face_detected(self):
        response = self.verify({"match": False, "reason": "no_face", "score": 0.0})
        self.assertEqual(response.json()["reason"], "no_face")

    def test_match_records_check_in_then_check_out(self):
        match = {"match": True, "employee_id": self.employee.id, "name": "Sara Hassan", "score": 0.71}
        first = self.verify(match).json()
        self.assertEqual(first["kind"], "check_in")
        AttendanceRecord.objects.update(recorded_at=timezone.now() - dt.timedelta(minutes=5))
        second = self.verify(match).json()
        self.assertEqual(second["kind"], "check_out")
        self.assertEqual(AttendanceRecord.objects.count(), 2)

    def test_repeat_scan_inside_cooldown_does_not_flip_the_state(self):
        match = {"match": True, "employee_id": self.employee.id, "name": "Sara Hassan", "score": 0.71}
        self.verify(match)
        again = self.verify(match).json()
        self.assertTrue(again["match"])
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["kind"], "check_in")
        self.assertEqual(AttendanceRecord.objects.count(), 1)

    def test_deactivated_employee_is_reported_separately(self):
        self.employee.active = False
        self.employee.save()
        response = self.verify({"match": True, "employee_id": self.employee.id, "name": "Sara Hassan", "score": 0.9})
        self.assertEqual(response.json()["reason"], "inactive")
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_face_service_down(self):
        with mock.patch("attendance.views.face_client.verify",
                        side_effect=face_client.FaceServiceError("unreachable")):
            response = post_json(self.client, "/api/verify", {"image_b64": "AAAA"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["reason"], "face_service_down")

    @override_settings(WORK_START="23:59", LATE_GRACE_MINUTES=0)
    def test_early_arrival_is_not_late(self):
        self.verify({"match": True, "employee_id": self.employee.id, "name": "Sara Hassan", "score": 0.8})
        self.assertFalse(AttendanceRecord.objects.get().is_late)

    @override_settings(WORK_START="00:00", LATE_GRACE_MINUTES=0)
    def test_arrival_after_the_grace_window_is_late(self):
        self.verify({"match": True, "employee_id": self.employee.id, "name": "Sara Hassan", "score": 0.8})
        self.assertTrue(AttendanceRecord.objects.get().is_late)


class SummaryTests(TestCase):
    def setUp(self):
        self.client.post("/admin/login", {"username": "admin", "password": "test-pass"})
        self.sara = Employee.objects.create(name="Sara Hassan")
        self.omar = Employee.objects.create(name="Omar Adel")
        Employee.objects.create(name="Nour Samir", active=False)

    def test_summary_needs_login(self):
        self.assertEqual(Client().get("/api/admin/summary").status_code, 401)

    def test_absent_and_totals(self):
        AttendanceRecord.objects.create(employee=self.sara, kind="check_in", recorded_at=timezone.now(), score=0.7)
        data = self.client.get("/api/admin/summary").json()
        self.assertEqual(data["totals"]["employees"], 2)
        self.assertEqual(data["totals"]["inside"], 1)
        self.assertEqual(data["totals"]["absent"], 1)
        self.assertEqual([p["name"] for p in data["absent"]], ["Omar Adel"])
        self.assertNotIn("Nour Samir", [row["name"] for row in data["per_employee"]])

    def test_summary_accepts_a_date_and_ignores_garbage(self):
        yesterday = (timezone.localdate() - dt.timedelta(days=1)).isoformat()
        self.assertEqual(self.client.get("/api/admin/summary?date=" + yesterday).json()["date"], yesterday)
        self.assertEqual(self.client.get("/api/admin/summary?date=not-a-date").json()["date"],
                         timezone.localdate().isoformat())

    def test_dashboard_renders(self):
        response = self.client.get("/admin")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sara Hassan")


class EmployeeToggleTests(TestCase):
    def setUp(self):
        self.client.post("/admin/login", {"username": "admin", "password": "test-pass"})
        self.employee = Employee.objects.create(name="Sara Hassan")

    def test_disable_and_enable(self):
        post_json(self.client, f"/api/employees/{self.employee.id}/deactivate", {})
        self.employee.refresh_from_db()
        self.assertFalse(self.employee.active)
        post_json(self.client, f"/api/employees/{self.employee.id}/activate", {})
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.active)


class HealthTests(TestCase):
    def test_health_is_public(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")


def at(day, hour, minute):
    return timezone.make_aware(dt.datetime.combine(day, dt.time(hour, minute)))


class DayLogTests(TestCase):
    """Check-in, break, check-out and net hours, built from the two scan kinds."""

    def setUp(self):
        self.client.post("/admin/login", {"username": "admin", "password": "test-pass"})
        self.sara = Employee.objects.create(name="Sara Hassan")
        self.today = timezone.localdate()

    def row(self, day=None):
        data = self.client.get("/api/admin/summary?date=" + (day or self.today).isoformat()).json()
        return data["per_employee"][0]

    def scan(self, kind, hour, minute, day=None):
        return AttendanceRecord.objects.create(
            employee=self.sara, kind=kind, recorded_at=at(day or self.today, hour, minute), score=0.8
        )

    def test_four_scans_give_a_break_and_net_hours_without_the_break(self):
        self.scan("check_in", 9, 0)
        self.scan("check_out", 13, 0)
        self.scan("check_in", 13, 30)
        self.scan("check_out", 17, 0)
        row = self.row()
        self.assertEqual(row["break_label"], "13:00 - 13:30")
        self.assertEqual(row["check_out"], "17:00")
        # 09:00-13:00 plus 13:30-17:00: the half hour break is the only part removed
        self.assertEqual(row["net"], "7h 30m")

    def test_a_day_with_no_break_scan_counts_in_full(self):
        self.scan("check_in", 9, 0)
        self.scan("check_out", 17, 0)
        row = self.row()
        self.assertIsNone(row["break_label"])
        self.assertEqual(row["net"], "8h 00m")

    def test_still_checked_in_has_no_check_out_and_counts_up_to_now(self):
        start = timezone.now() - dt.timedelta(hours=2)
        AttendanceRecord.objects.create(employee=self.sara, kind="check_in", recorded_at=start, score=0.8)
        row = self.row()
        self.assertIsNone(row["check_out"])
        self.assertTrue(row["net_open"])
        self.assertAlmostEqual(row["net_seconds"], 7200, delta=120)

    def test_a_past_day_left_open_shows_no_checkout_instead_of_hours_to_now(self):
        yesterday = self.today - dt.timedelta(days=1)
        self.scan("check_in", 9, 0, day=yesterday)
        row = self.row(yesterday)
        self.assertIsNone(row["check_out"])
        self.assertEqual(row["net"], "0h 00m")
        html = self.client.get("/admin?date=" + yesterday.isoformat()).content.decode()
        self.assertIn("No check-out", html)

    def test_activity_puts_the_newest_scan_first(self):
        self.scan("check_in", 9, 0)
        self.scan("check_out", 12, 0)
        data = self.client.get("/api/admin/summary").json()
        self.assertEqual(data["activity"][0]["action"], "checked out")
        self.assertEqual(data["activity"][0]["name"], "Sara Hassan")

    def test_disabled_employee_history_stays_visible(self):
        self.scan("check_in", 9, 0)
        self.sara.active = False
        self.sara.save()
        row = self.row()
        self.assertFalse(row["active"])
        self.assertEqual(row["check_in"], "09:00")

    def test_dashboard_renders_the_log_and_the_account_controls(self):
        self.scan("check_in", 9, 0)
        response = self.client.get("/admin")
        self.assertEqual(response.status_code, 200)
        for fragment in ("Log for the day", "Net hours", "Live activity", "System status",
                         'data-toggle="%d"' % self.sara.id, "Updated just now"):
            self.assertContains(response, fragment)
