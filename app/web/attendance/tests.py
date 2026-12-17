"""Behaviour tests for the attendance flow.

Run inside the stack with `make test`, or locally with any Django settings module:
    python manage.py test attendance
"""
import base64
import datetime as dt
import json
import pathlib
from unittest import mock

from django.conf import settings
from django.db.models import ProtectedError
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from attendance import face_client, services
from attendance.auth import EMPLOYEE_COOKIE
from attendance.models import AttendanceRecord, Employee, FixRequest, LeaveRequest, Schedule


ADMIN_LOGIN = {"username": "admin", "password": "test-pass"}
# A scan posts a short burst of frames, not one image.
FRAMES = ["AAAA", "AAAA", "AAAA"]


def post_json(client, url, payload, **extra):
    token = client.cookies.get("csrftoken")
    headers = {"HTTP_X_CSRFTOKEN": token.value if token else ""}
    headers.update(extra)
    return client.post(url, data=json.dumps(payload), content_type="application/json", **headers)


def login_owner(client):
    return client.post("/admin/login", ADMIN_LOGIN)


def make_employee(name="Sara Hassan", active=True):
    """An employee with a generated login, the way the admin creates one."""
    employee, password = services.create_employee(name)
    if not active:
        employee.active = False
        employee.save(update_fields=["active"])
    return employee, password


def at(day, hour, minute):
    return timezone.make_aware(dt.datetime.combine(day, dt.time(hour, minute)))


def freeze_clock(test, when):
    """Pin the app's clock so a test scans at the hour it chose, not at the hour it runs."""
    patcher = mock.patch("attendance.services.timezone.now", return_value=when)
    patcher.start()
    test.addCleanup(patcher.stop)


def set_schedule(weekday, start, end, break_start=None, break_end=None, working_day=True, grace=0):
    """Write one weekday row of the weekly schedule."""
    def parse(value):
        if value is None:
            return None
        hour, minute = (int(part) for part in value.split(":"))
        return dt.time(hour, minute)

    row, _ = Schedule.objects.update_or_create(
        weekday=weekday,
        defaults={
            "working_day": working_day,
            "shift_start": parse(start),
            "shift_end": parse(end),
            "break_start": parse(break_start),
            "break_end": parse(break_end),
            "grace_minutes": grace,
        },
    )
    return row


def scan_through(client, match, turn_report=None, kind="check_in", confirm=False):
    """A whole scan the way the page does it: match, the turn it asked for, then the punch.

    The punch is chosen, never guessed: `kind` is what the person taps. Returns the response
    that decided the outcome: the verify answer when the face did not match, the turn answer
    when the burst did not show a turn, and the punch answer when it did.
    """
    with mock.patch("attendance.views.face_client.verify", return_value=match):
        asked = post_json(client, "/api/verify", {"frames": FRAMES})
    data = asked.json()
    if data.get("match") and data.get("token"):
        # Liveness is off: the matched face already opened the panel, so the punch is next.
        return post_json(client, "/api/punch", {
            "token": data["token"], "kind": kind, "confirm": confirm,
        })
    if data.get("reason") != "turn_needed":
        return asked
    report = turn_report
    if report is None:
        report = {"turn": True, "direction": data.get("direction"), "seen": 16,
                  "best_turn": 0.9, "needed": 0.5}
    with mock.patch("attendance.views.face_client.turn", return_value=report):
        watched = post_json(client, "/api/turn", {"token": data["token"], "frames": FRAMES})
    if not watched.json().get("turn"):
        return watched
    return post_json(client, "/api/punch", {
        "token": watched.json()["token"], "kind": kind, "confirm": confirm,
    })


class LoginTests(TestCase):
    def test_login_page_renders(self):
        response = self.client.get("/admin/login")
        self.assertEqual(response.status_code, 200)
        self.assertIn("csrftoken", response.cookies)
        # One form, two kinds of account.
        self.assertContains(response, 'name="username"')
        self.assertContains(response, 'name="password"')

    def test_wrong_password_is_rejected(self):
        response = self.client.post("/admin/login", {"username": "admin", "password": "nope"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Wrong username or password.")

    def test_correct_password_signs_in(self):
        response = login_owner(self.client)
        self.assertRedirects(response, "/admin", fetch_redirect_response=False)

    def test_admin_page_requires_login(self):
        response = self.client.get("/admin")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login", response["Location"])

    def test_trailing_slash_on_admin_does_not_404(self):
        """The dashboard used to be reachable only at /admin, so /admin/ returned 404."""
        login_owner(self.client)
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

    def test_employee_signs_in_on_their_own_page(self):
        employee, password = make_employee()
        response = self.client.post("/login", {"username": employee.username, "password": password})
        self.assertRedirects(response, "/me", fetch_redirect_response=False)
        self.assertEqual(self.client.get("/me").status_code, 200)

    def test_employee_page_renders_on_its_own(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="username"')
        self.assertContains(response, 'name="password"')
        # Nothing on the employee page invites anyone to the owner page.
        self.assertNotContains(response, "/admin")

    def test_owner_page_does_not_invite_employees(self):
        response = self.client.get("/admin/login")
        self.assertContains(response, "Owner sign in")
        self.assertNotContains(response, "/login")

    def test_owner_page_refuses_employee_credentials(self):
        employee, password = make_employee()
        response = self.client.post("/admin/login", {"username": employee.username, "password": password})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Wrong username or password.")
        # Not signed in as either kind of account.
        self.assertEqual(self.client.get("/admin").status_code, 302)
        self.assertEqual(self.client.get("/me").status_code, 302)

    def test_owner_credentials_on_the_employee_page_reach_the_dashboard(self):
        response = self.client.post("/login", ADMIN_LOGIN)
        self.assertRedirects(response, "/admin", fetch_redirect_response=False)

    def test_an_owner_can_use_the_employee_page_without_signing_out(self):
        login_owner(self.client)
        page = self.client.get("/login")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Sign in to see your attendance")
        # The dashboard is still open in the same session.
        self.assertEqual(self.client.get("/admin").status_code, 200)

    def test_an_employee_sign_in_leaves_the_owner_session_open(self):
        employee, password = make_employee()
        login_owner(self.client)
        response = self.client.post("/login", {"username": employee.username, "password": password})
        self.assertRedirects(response, "/me", fetch_redirect_response=False)
        # The employee has their own cookie, so the dashboard stays open beside it.
        self.assertEqual(self.client.get("/admin").status_code, 200)
        self.assertEqual(self.client.get("/me").status_code, 200)

    def test_employee_password_is_not_stored_in_the_clear(self):
        employee, password = make_employee()
        employee.refresh_from_db()
        self.assertNotEqual(employee.password, password)
        self.assertTrue(employee.password.startswith("pbkdf2_"))
        self.assertTrue(employee.check_password(password))

    def test_a_disabled_employee_cannot_sign_in(self):
        employee, password = make_employee(active=False)
        response = self.client.post("/login", {"username": employee.username, "password": password})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "That account is disabled.")
        self.assertEqual(self.client.get("/me").status_code, 302)

    def test_an_employee_with_no_username_cannot_sign_in_until_a_reset_gives_one(self):
        """Staff from before sign-in existed had no username; a reset now supplies one."""
        employee, _ = make_employee()
        employee.username = None
        employee.save(update_fields=["username"])
        wrong = self.client.post("/login", {"username": "sara", "password": "whatever"})
        self.assertContains(wrong, "No employee has that username.")

    def test_a_wrong_password_says_the_password_is_the_problem(self):
        employee, password = make_employee()
        response = self.client.post("/login", {"username": employee.username, "password": "not-it"})
        self.assertContains(response, "That password does not match.")

    def test_the_owner_typing_a_wrong_password_on_the_employee_page_is_not_told_about_employees(self):
        response = self.client.post("/login", {"username": "admin", "password": "not-it"})
        self.assertContains(response, "Wrong username or password.")
        self.assertNotContains(response, "No employee has that username.")

    def test_employee_cannot_open_the_owner_dashboard(self):
        employee, password = make_employee()
        self.client.post("/login", {"username": employee.username, "password": password})
        response = self.client.get("/admin")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login", response["Location"])
        self.assertEqual(self.client.get("/api/admin/summary").status_code, 401)

    def test_the_owner_sign_in_leaves_the_employee_session_open(self):
        employee, password = make_employee()
        self.client.post("/login", {"username": employee.username, "password": password})
        login_owner(self.client)
        self.assertEqual(self.client.get("/admin").status_code, 200)
        # The employee cookie is untouched, so /me still opens in the same browser.
        self.assertEqual(self.client.get("/me").status_code, 200)

    def test_home_sends_a_signed_in_employee_to_their_own_page(self):
        employee, password = make_employee()
        self.client.post("/login", {"username": employee.username, "password": password})
        self.assertRedirects(self.client.get("/"), "/me", fetch_redirect_response=False)


class EnrollTests(TestCase):
    def setUp(self):
        login_owner(self.client)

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
    def test_enroll_returns_a_username_and_a_one_time_password(self, enroll):
        enroll.return_value = {"ok": True}
        data = post_json(self.client, "/api/enroll", {"name": "Sara Hassan", "image_b64": "AAAA"}).json()
        self.assertEqual(data["username"], "sara.hassan")
        self.assertTrue(data["password"])
        employee = Employee.objects.get(id=data["employee_id"])
        self.assertTrue(employee.check_password(data["password"]))

    @mock.patch("attendance.views.face_client.enroll")
    def test_enroll_without_a_face_rolls_back(self, enroll):
        enroll.side_effect = face_client.FaceServiceError("no face", status=422)
        response = post_json(self.client, "/api/enroll", {"name": "Sara Hassan", "image_b64": "AAAA"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(Employee.objects.count(), 0)

    @mock.patch("attendance.views.face_client.enroll")
    def test_oversized_image_is_rejected_by_the_view(self, enroll):
        with override_settings(MAX_IMAGE_B64_BYTES=10):
            response = post_json(self.client, "/api/enroll", {"name": "Sara", "image_b64": "A" * 50})
        self.assertEqual(response.status_code, 400)
        enroll.assert_not_called()


class ResetPasswordTests(TestCase):
    def setUp(self):
        login_owner(self.client)
        self.employee, self.password = make_employee()

    def test_reset_returns_a_new_password_that_works(self):
        response = post_json(self.client, f"/api/employees/{self.employee.id}/reset-password", {})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertNotEqual(data["password"], self.password)
        self.assertTrue(data["username"])

        client = Client()
        old = client.post("/login", {"username": self.employee.username, "password": self.password})
        self.assertContains(old, "That password does not match.")
        new = client.post("/login", {"username": self.employee.username, "password": data["password"]})
        self.assertRedirects(new, "/me", fetch_redirect_response=False)

    def test_reset_gives_a_username_to_an_employee_that_has_none(self):
        """The reset window used to show a new password next to an empty username."""
        self.employee.username = None
        self.employee.save(update_fields=["username"])
        data = post_json(self.client, f"/api/employees/{self.employee.id}/reset-password", {}).json()
        self.assertTrue(data["username"])
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.username, data["username"])
        client = Client()
        response = client.post("/login", {"username": data["username"], "password": data["password"]})
        self.assertRedirects(response, "/me", fetch_redirect_response=False)

    def test_reset_says_when_the_account_is_disabled(self):
        self.employee.active = False
        self.employee.save(update_fields=["active"])
        data = post_json(self.client, f"/api/employees/{self.employee.id}/reset-password", {}).json()
        self.assertIs(data["active"], False)

    def test_reset_needs_the_owner(self):
        self.assertEqual(post_json(Client(), f"/api/employees/{self.employee.id}/reset-password", {}).status_code, 401)

    def test_reset_of_a_missing_employee_is_a_404(self):
        self.assertEqual(post_json(self.client, "/api/employees/9999/reset-password", {}).status_code, 404)


class ScheduleTests(TestCase):
    def setUp(self):
        login_owner(self.client)

    def payload(self, **overrides):
        rows = []
        for weekday in range(7):
            row = {
                "weekday": weekday,
                "working_day": True,
                "shift_start": "08:00",
                "shift_end": "17:00",
                "break_start": "12:00",
                "break_end": "13:00",
            }
            row.update(overrides)
            rows.append(row)
        return {"rows": rows, "grace_minutes": 15}

    def test_migration_seeds_one_row_per_weekday(self):
        self.assertEqual(Schedule.objects.count(), 7)
        self.assertEqual(sorted(Schedule.objects.values_list("weekday", flat=True)), list(range(7)))
        for row in Schedule.objects.all():
            self.assertTrue(row.working_day)
            self.assertLess(row.shift_start, row.shift_end)

    def test_schedule_page_requires_the_owner(self):
        self.assertEqual(Client().get("/schedule").status_code, 302)

    def test_schedule_page_lists_the_seven_days(self):
        response = self.client.get("/schedule")
        self.assertEqual(response.status_code, 200)
        for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"):
            self.assertContains(response, day)
        self.assertContains(response, 'id="schedule-table"')
        self.assertContains(response, 'id="copy-monday"')

    def test_saving_the_week_stores_every_day(self):
        response = post_json(self.client, "/api/schedule", self.payload())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["rows"][0]["shift_start"], "08:00")
        row = Schedule.objects.get(weekday=0)
        self.assertEqual(row.shift_start, dt.time(8, 0))
        self.assertEqual(row.break_start, dt.time(12, 0))
        self.assertEqual(row.grace_minutes, 15)
        self.assertEqual(Schedule.objects.filter(grace_minutes=15).count(), 7)

    def test_copy_monday_to_all_days_saves_identical_rows(self):
        """The copy button fills the form; the saved result is seven identical rows."""
        monday = {"working_day": True, "shift_start": "07:30", "shift_end": "15:30",
                  "break_start": "11:00", "break_end": "11:45"}
        rows = [dict(weekday=weekday, **monday) for weekday in range(7)]
        self.assertEqual(post_json(self.client, "/api/schedule", {"rows": rows, "grace_minutes": 5}).status_code, 200)
        for row in Schedule.objects.all():
            self.assertEqual(row.shift_start, dt.time(7, 30))
            self.assertEqual(row.break_end, dt.time(11, 45))
            self.assertEqual(row.grace_minutes, 5)

    def test_a_shift_that_ends_before_it_starts_is_refused(self):
        response = post_json(self.client, "/api/schedule", self.payload(shift_start="17:00", shift_end="08:00"))
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()["problems"])
        self.assertEqual(Schedule.objects.get(weekday=0).shift_start, dt.time(9, 0))

    def test_a_break_outside_the_shift_is_refused_with_a_reason(self):
        response = post_json(self.client, "/api/schedule", self.payload(break_start="18:00", break_end="19:00"))
        self.assertEqual(response.status_code, 400)
        self.assertIn("the break has to sit inside the shift", response.json()["problems"][0])

    def test_half_a_break_is_refused(self):
        response = post_json(self.client, "/api/schedule", self.payload(break_end=""))
        self.assertEqual(response.status_code, 400)

    def test_grace_outside_the_allowed_range_is_refused(self):
        body = self.payload()
        body["grace_minutes"] = 600
        self.assertEqual(post_json(self.client, "/api/schedule", body).status_code, 400)

    def test_schedule_api_needs_the_owner(self):
        self.assertEqual(post_json(Client(), "/api/schedule", self.payload()).status_code, 401)

    def test_net_hours_subtract_the_break(self):
        row = set_schedule(0, "08:00", "17:00", "12:00", "13:00")
        self.assertEqual(row.net_minutes(), 8 * 60)
        row = set_schedule(1, "08:00", "17:00")
        self.assertEqual(row.net_minutes(), 9 * 60)


class PunchModelTests(TestCase):
    """The punch the person chooses is the punch that is recorded.

    Nothing here reads the clock to decide what a scan was: the clock only decides whether
    a punch needs a question first, and whether a check-in is too early.
    """

    def setUp(self):
        self.today = timezone.localdate()
        self.employee, _ = make_employee()
        set_schedule(self.today.weekday(), "08:00", "18:00", "13:00", "14:00")
        self.payload = services.schedule_payload(self.today)

    def record(self, kind, hour, minute):
        return AttendanceRecord.objects.create(
            employee=self.employee, kind=kind, recorded_at=at(self.today, hour, minute), score=0.8
        )

    def punch(self, kind, hour, minute, confirm=False):
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, hour, minute)):
            return services.record_punch(self.employee.id, kind, 0.9, confirm=confirm)

    def test_the_first_punch_is_whatever_the_person_chose(self):
        record, status, _ = self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.CHECK_IN)

    def test_a_break_outside_the_break_window_is_recorded_without_a_question(self):
        # The window is a reminder now: it never decides that a punch was something else.
        self.record(AttendanceRecord.CHECK_IN, 8, 55)
        record, status, _ = self.punch(AttendanceRecord.BREAK_START, 11, 0)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.BREAK_START)

    def test_the_person_can_end_the_break_they_started(self):
        self.record(AttendanceRecord.CHECK_IN, 8, 55)
        self.record(AttendanceRecord.BREAK_START, 13, 10)
        record, status, _ = self.punch(AttendanceRecord.BREAK_END, 13, 40)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.BREAK_END)

    def test_a_check_out_right_after_the_check_in_asks_first(self):
        self.record(AttendanceRecord.CHECK_IN, 8, 55)
        record, status, extra = self.punch(AttendanceRecord.CHECK_OUT, 8, 56)
        self.assertIsNone(record)
        self.assertEqual(status, "confirm")
        self.assertIn("Check out now?", extra["guard"]["title"])
        self.assertIn("0h 01m", extra["guard"]["chip"])
        self.assertEqual(AttendanceRecord.objects.filter(kind=AttendanceRecord.CHECK_OUT).count(), 0)

    def test_the_same_check_out_lands_once_the_person_says_yes(self):
        self.record(AttendanceRecord.CHECK_IN, 8, 55)
        record, status, _ = self.punch(AttendanceRecord.CHECK_OUT, 8, 56, confirm=True)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.CHECK_OUT)

    def test_a_break_with_no_check_in_asks_first_and_then_records(self):
        record, status, extra = self.punch(AttendanceRecord.BREAK_START, 13, 10)
        self.assertIsNone(record)
        self.assertEqual(status, "confirm")
        self.assertIn("without checking in", extra["guard"]["title"])
        record, status, _ = self.punch(AttendanceRecord.BREAK_START, 13, 10, confirm=True)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.BREAK_START)

    def test_a_punch_after_the_check_out_is_refused(self):
        self.record(AttendanceRecord.CHECK_IN, 8, 55)
        self.record(AttendanceRecord.CHECK_OUT, 17, 0)
        record, status, extra = self.punch(AttendanceRecord.CHECK_OUT, 17, 5)
        self.assertIsNone(record)
        self.assertEqual(status, "not_now")
        self.assertIn("already closed", extra["message"])

    def test_a_second_check_in_is_refused(self):
        self.record(AttendanceRecord.CHECK_IN, 8, 55)
        record, status, extra = self.punch(AttendanceRecord.CHECK_IN, 9, 30)
        self.assertIsNone(record)
        self.assertEqual(status, "not_now")
        self.assertIn("already checked in", extra["message"])

    def test_a_second_break_in_the_same_day_is_recorded(self):
        # A day can hold more than one break: the second one is a punch like any other.
        self.record(AttendanceRecord.CHECK_IN, 8, 55)
        self.record(AttendanceRecord.BREAK_START, 13, 0)
        self.record(AttendanceRecord.BREAK_END, 13, 20)
        record, status, _ = self.punch(AttendanceRecord.BREAK_START, 15, 0)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.BREAK_START)
        self.assertEqual(len(services.punch_state(self.employee)["breaks"]), 2)

    def test_starting_a_break_while_on_one_is_refused(self):
        self.record(AttendanceRecord.CHECK_IN, 8, 55)
        self.record(AttendanceRecord.BREAK_START, 13, 0)
        record, status, extra = self.punch(AttendanceRecord.BREAK_START, 13, 10)
        self.assertIsNone(record)
        self.assertEqual(status, "not_now")
        self.assertIn("End it before you start another one", extra["message"])

    def test_ending_a_break_that_was_never_started_is_refused(self):
        self.record(AttendanceRecord.CHECK_IN, 8, 55)
        record, status, extra = self.punch(AttendanceRecord.BREAK_END, 14, 0)
        self.assertIsNone(record)
        self.assertEqual(status, "not_now")
        self.assertIn("not on a break", extra["message"])

    def test_the_panel_offers_the_next_step_and_the_others_beside_it(self):
        panel = services.punch_panel(self.employee)
        self.assertEqual(panel["primary"]["kind"], AttendanceRecord.CHECK_IN)
        kinds = [action["kind"] for action in panel["secondary"]]
        self.assertIn(AttendanceRecord.CHECK_OUT, kinds)
        self.assertNotIn(AttendanceRecord.BREAK_END, kinds)

    def test_the_panel_moves_on_after_a_check_in(self):
        self.record(AttendanceRecord.CHECK_IN, 8, 55)
        panel = services.punch_panel(self.employee)
        # This punch carries no shift end of its own, so there is no end to wait for: the
        # check-out is the one punch left, and the panel says so.
        self.assertEqual(panel["primary"]["kind"], AttendanceRecord.CHECK_OUT)
        self.assertIn("Checked in at", panel["state_line"])

    def test_undo_takes_a_punch_back_inside_the_minute(self):
        record, _, _ = self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        taken, status = services.undo_punch(self.employee.id, record.id, now=record.recorded_at + dt.timedelta(seconds=30))
        self.assertIsNone(status)
        self.assertEqual(taken.id, record.id)
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_undo_is_refused_after_the_minute(self):
        record, _, _ = self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        taken, status = services.undo_punch(self.employee.id, record.id, now=record.recorded_at + dt.timedelta(seconds=61))
        self.assertIsNone(taken)
        self.assertEqual(status, "expired")
        self.assertEqual(AttendanceRecord.objects.count(), 1)


class ScanRuleTests(TestCase):
    """The agreed scan rules, one test per rule.

    Shift 09:00-17:00, break window 13:00-14:00, five minute grace.
    """

    def setUp(self):
        self.today = timezone.localdate()
        self.employee, _ = make_employee()
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00", grace=5)
        self.payload = services.schedule_payload(self.today)

    def record(self, kind, hour, minute, day=None, **extra):
        """A scan, carrying the hours in force that day the way a real scan does."""
        snapshot = {
            "shift_start": self.payload["shift_start"],
            "shift_end": self.payload["shift_end"],
            "break_start": self.payload["break_start"],
            "break_end": self.payload["break_end"],
            "grace_minutes": self.payload["grace_minutes"],
        }
        snapshot.update(extra)
        return AttendanceRecord.objects.create(
            employee=self.employee, kind=kind,
            recorded_at=at(day or self.today, hour, minute), score=0.8, **snapshot
        )

    # Rule 1: a check-in opens thirty minutes before the shift and no earlier.

    def test_a_check_in_more_than_thirty_minutes_early_is_refused(self):
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 8, 29)):
            record, status, _ = services.record_punch(self.employee.id, AttendanceRecord.CHECK_IN, 0.9)
        self.assertIsNone(record)
        self.assertEqual(status, "too_early")

    def test_a_check_in_thirty_minutes_early_is_accepted(self):
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 8, 30)):
            record, status, _ = services.record_punch(self.employee.id, AttendanceRecord.CHECK_IN, 0.9)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.CHECK_IN)

    def test_an_early_scan_writes_nothing_and_says_why(self):
        match = {"match": True, "employee_id": self.employee.id, "name": "Sara Hassan", "score": 0.9}
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 7, 0)):
            data = scan_through(Client(), match, kind=AttendanceRecord.CHECK_IN).json()
        self.assertEqual(data["reason"], "too_early")
        self.assertEqual(data["shift_start"], "09:00")
        self.assertEqual(data["earliest"], "08:30")
        self.assertIn("09:00", data["message"])
        self.assertIn("08:30", data["message"])
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_a_rest_day_records_nothing_however_early_it_is(self):
        # The admin's rest day wins over the early rule: the scan is not "too early", it is
        # a day nobody is expected in, so it records nothing and says which it is.
        set_schedule(self.today.weekday(), "09:00", "17:00", working_day=False)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 6, 0)):
            record, status, _ = services.record_punch(self.employee.id, AttendanceRecord.CHECK_IN, 0.9)
        self.assertIsNone(record)
        self.assertEqual(status, "rest_day")

    # Rule 2: five minutes of grace after the shift start.

    def test_five_minutes_late_is_inside_the_grace(self):
        self.assertEqual(services.late_for(at(self.today, 9, 5), self.payload), 0)

    def test_one_minute_past_the_grace_is_late(self):
        self.assertEqual(services.late_for(at(self.today, 9, 6), self.payload), 1)

    def test_lateness_is_kept_to_the_minute(self):
        self.assertEqual(services.late_for(at(self.today, 9, 6) + dt.timedelta(seconds=30), self.payload), 1)

    def test_five_minutes_is_the_default_grace(self):
        self.assertEqual(settings.LATE_GRACE_MINUTES, 5)
        self.assertEqual(Schedule._meta.get_field("grace_minutes").default, 5)
        self.assertEqual(AttendanceRecord._meta.get_field("grace_minutes").default, 5)

    # Rule 3: one break a day, started and ended by the person's own punches.

    def test_a_break_punch_outside_the_window_is_still_a_break(self):
        self.record(AttendanceRecord.CHECK_IN, 9, 0)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 11, 0)):
            record, status, _ = services.record_punch(self.employee.id, AttendanceRecord.BREAK_START, 0.9)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.BREAK_START)

    def test_the_break_is_ended_by_the_person_not_by_the_clock(self):
        self.record(AttendanceRecord.CHECK_IN, 9, 0)
        self.record(AttendanceRecord.BREAK_START, 13, 5)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 13, 40)):
            record, status, _ = services.record_punch(self.employee.id, AttendanceRecord.BREAK_END, 0.9)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.BREAK_END)

    def test_a_second_break_is_recorded_too(self):
        # A break does not use the day up: the second one is a punch like the first, and
        # the two are added together for the day's break total.
        self.record(AttendanceRecord.CHECK_IN, 9, 0)
        self.record(AttendanceRecord.BREAK_START, 13, 5)
        self.record(AttendanceRecord.BREAK_END, 13, 20)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 15, 40)):
            record, status, _ = services.record_punch(self.employee.id, AttendanceRecord.BREAK_START, 0.9)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.BREAK_START)

    def test_four_punches_make_the_day_the_person_asked_for(self):
        punches = [
            (AttendanceRecord.CHECK_IN, 9, 0),
            (AttendanceRecord.BREAK_START, 13, 5),
            (AttendanceRecord.BREAK_END, 13, 20),
            (AttendanceRecord.CHECK_OUT, 13, 35),
        ]
        record = None
        status = None
        for kind, hour, minute in punches:
            with mock.patch("attendance.services.timezone.now", return_value=at(self.today, hour, minute)):
                record, status, _ = services.record_punch(self.employee.id, kind, 0.9, confirm=True)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.CHECK_OUT)
        self.assertEqual(
            list(AttendanceRecord.objects.order_by("recorded_at").values_list("kind", flat=True)),
            [AttendanceRecord.CHECK_IN, AttendanceRecord.BREAK_START, AttendanceRecord.BREAK_END,
             AttendanceRecord.CHECK_OUT],
        )

    # Rule 4: a long break is recorded as it happened and flagged for the manager.

    def test_a_break_that_ran_long_is_recorded_and_flagged_with_the_difference(self):
        self.record(AttendanceRecord.CHECK_IN, 9, 0)
        self.record(AttendanceRecord.BREAK_START, 13, 0)
        self.record(AttendanceRecord.BREAK_END, 14, 25)
        # Frozen inside the shift on purpose: after the shift ends the day also reports
        # "No check-out", which is right but is not what this test is about.
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 14, 30)):
            facts = services.day_detail(self.employee, self.today)
        self.assertEqual(facts["break_text"], "13:00 - 14:25")
        self.assertEqual(facts["flag"], "Break ran 25 min past the window")
        self.assertEqual(facts["flag_minutes"], 25)

    def test_a_break_nobody_ended_is_flagged_and_nothing_is_written_for_them(self):
        self.record(AttendanceRecord.CHECK_IN, 9, 0)
        start = self.record(AttendanceRecord.BREAK_START, 13, 0)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 15, 0)):
            services.flag_unfinished(self.today)
        # No break-end is invented: the app never punches for somebody.
        self.assertFalse(
            AttendanceRecord.objects.filter(kind=AttendanceRecord.BREAK_END).exists()
        )
        start.refresh_from_db()
        self.assertEqual(start.flag, AttendanceRecord.FLAG_BREAK_NOT_ENDED)
        self.assertIn("Break was never ended", services.day_detail(self.employee, self.today)["flag"])

    # Rule 5: no rounding anywhere.

    def test_the_day_is_kept_to_the_minute(self):
        self.record(AttendanceRecord.CHECK_IN, 9, 7)
        self.record(AttendanceRecord.CHECK_OUT, 17, 52)
        facts = services.day_detail(self.employee, self.today)
        self.assertEqual(facts["net_seconds"], (8 * 60 + 45) * 60)
        self.assertEqual(facts["net"], "8h 45m")

    def test_a_spare_minute_is_not_rounded_up(self):
        self.record(AttendanceRecord.CHECK_IN, 9, 0)
        out = self.record(AttendanceRecord.CHECK_OUT, 17, 0)
        AttendanceRecord.objects.filter(id=out.id).update(
            recorded_at=at(self.today, 17, 0) + dt.timedelta(seconds=59)
        )
        self.assertEqual(services.day_detail(self.employee, self.today)["net"], "8h 00m")

    # Rule 6: a check-out is accepted any time after the check-in.

    def test_a_check_out_right_after_the_check_in_is_accepted(self):
        self.record(AttendanceRecord.CHECK_IN, 9, 0)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 9, 30)):
            record, status, _ = services.record_punch(self.employee.id, AttendanceRecord.CHECK_OUT, 0.9)
        # More than 30 minutes before the shift ends with no approved request asks first.
        self.assertEqual(status, "confirm")
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 9, 30)):
            record, status, _ = services.record_punch(
                self.employee.id, AttendanceRecord.CHECK_OUT, 0.9, confirm=True)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.CHECK_OUT)

    def test_time_after_the_shift_end_is_overtime(self):
        self.record(AttendanceRecord.CHECK_IN, 9, 0)
        self.record(AttendanceRecord.CHECK_OUT, 18, 30)
        facts = services.day_detail(self.employee, self.today)
        self.assertEqual(facts["overtime_seconds"], 90 * 60)
        self.assertEqual(facts["overtime"], "1h 30m")
        self.assertEqual(facts["net"], "9h 30m")

    # Rule 7: a missing check-out reminds the employee and flags the day.

    def test_the_reminder_waits_ten_minutes_after_the_shift_end(self):
        self.record(AttendanceRecord.CHECK_IN, 9, 0)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 17, 9)):
            reminder = services.employee_today(self.employee)["reminder"] or ""
        self.assertNotIn("not checked out", reminder)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 17, 10)):
            reminder = services.employee_today(self.employee)["reminder"]
        self.assertIn("17:00", reminder)
        self.assertIn("not checked out", reminder)

    def test_no_reminder_once_the_day_is_checked_out(self):
        self.record(AttendanceRecord.CHECK_IN, 9, 0)
        self.record(AttendanceRecord.CHECK_OUT, 17, 0)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 18, 0)):
            self.assertIsNone(services.employee_today(self.employee)["reminder"])

    def test_a_missing_check_out_is_flagged_on_the_dashboard(self):
        self.record(AttendanceRecord.CHECK_IN, 9, 0)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 17, 10)):
            summary = services.day_summary(self.today)
        row = next(r for r in summary["per_employee"] if r["employee_id"] == self.employee.id)
        self.assertEqual(row["flag"], "No check-out")
        self.assertEqual(row["flag_minutes"], 10)

    # Rule 8: the day closes at the check-out, and a scan after midnight is a new day.

    def test_a_punch_after_the_check_out_is_refused_and_writes_nothing(self):
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 9, 0)):
            services.record_punch(self.employee.id, AttendanceRecord.CHECK_IN, 0.9)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 17, 0)):
            services.record_punch(self.employee.id, AttendanceRecord.CHECK_OUT, 0.9)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 17, 30)):
            record, status, _ = services.record_punch(self.employee.id, AttendanceRecord.CHECK_IN, 0.9)
        self.assertIsNone(record)
        self.assertEqual(status, "not_now")
        self.assertEqual(AttendanceRecord.objects.count(), 2)

    def test_a_punch_after_midnight_belongs_to_the_new_day(self):
        tomorrow = self.today + dt.timedelta(days=1)
        set_schedule(tomorrow.weekday(), "00:00", "08:00")
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 9, 0)):
            services.record_punch(self.employee.id, AttendanceRecord.CHECK_IN, 0.9)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 17, 0)):
            services.record_punch(self.employee.id, AttendanceRecord.CHECK_OUT, 0.9)
        with mock.patch("attendance.services.timezone.now", return_value=at(tomorrow, 0, 5)):
            record, status, _ = services.record_punch(self.employee.id, AttendanceRecord.CHECK_IN, 0.9)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.CHECK_IN)
        self.assertEqual(timezone.localtime(record.recorded_at).date(), tomorrow)

    # Rule 9: a break window outside the shift is refused, and the admin is told why.

    def test_a_break_window_outside_the_shift_is_refused_with_a_reason(self):
        rows = [{
            "weekday": weekday, "working_day": True, "shift_start": "09:00", "shift_end": "17:00",
            "break_start": "18:00", "break_end": "19:00",
        } for weekday in range(7)]
        problems = services.save_schedule(rows, 5)
        self.assertTrue(problems)
        self.assertIn("the break has to sit inside the shift", problems[0])
        self.assertEqual(Schedule.objects.get(weekday=0).break_start, dt.time(13, 0))


class AutoCloseTests(TestCase):
    """A day nobody checked out of is closed at its shift end once its grace runs out.

    Shift 09:00-17:00, so the thirty minutes of grace are over at 17:30.
    """

    def setUp(self):
        self.today = timezone.localdate()
        self.employee, _ = make_employee()
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00")
        # The snapshot a real punch carries: the day keeps the hours it was measured on.
        self.check_in = AttendanceRecord.objects.create(
            employee=self.employee, kind=AttendanceRecord.CHECK_IN,
            recorded_at=at(self.today, 9, 0), score=0.8,
            shift_start=dt.time(9, 0), shift_end=dt.time(17, 0),
            break_start=dt.time(13, 0), break_end=dt.time(14, 0), grace_minutes=0,
        )

    def close_at(self, hour, minute):
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, hour, minute)):
            return services.close_stale_days(self.today, employee=self.employee)

    def check_outs(self):
        return AttendanceRecord.objects.filter(kind=AttendanceRecord.CHECK_OUT)

    def test_a_day_past_its_grace_is_closed_at_its_shift_end(self):
        self.assertEqual(self.close_at(17, 30), 1)
        out = self.check_outs().get()
        self.assertEqual(out.source, AttendanceRecord.SOURCE_AUTO)
        self.assertEqual(out.flag, AttendanceRecord.FLAG_AUTO_CHECK_OUT)
        # Closed at the end of the shift, not at the hour the app noticed and not on the
        # last punch: a forgotten check-out must not read as a day of no work.
        self.assertEqual(timezone.localtime(out.recorded_at), at(self.today, 17, 0))
        detail = services.day_detail(self.employee, self.today)
        self.assertEqual(detail["check_out"], "17:00")

    def test_a_late_break_end_is_not_left_after_the_check_out(self):
        AttendanceRecord.objects.create(
            employee=self.employee, kind=AttendanceRecord.BREAK_START,
            recorded_at=at(self.today, 16, 0), score=0.8)
        AttendanceRecord.objects.create(
            employee=self.employee, kind=AttendanceRecord.BREAK_END,
            recorded_at=at(self.today, 18, 0), score=0.8)
        self.assertEqual(self.close_at(18, 30), 1)
        out = self.check_outs().get()
        # The day can only end after the last punch it holds.
        self.assertEqual(timezone.localtime(out.recorded_at), at(self.today, 18, 0))

    def test_a_day_inside_its_grace_stays_open(self):
        self.assertEqual(self.close_at(17, 29), 0)
        self.assertFalse(self.check_outs().exists())

    def test_it_closes_a_day_once(self):
        self.assertEqual(self.close_at(17, 35), 1)
        self.assertEqual(self.close_at(18, 0), 0)
        self.assertEqual(self.check_outs().count(), 1)

    def test_a_day_with_no_check_in_is_left_alone(self):
        other, _ = make_employee("Omar Ali")
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 18, 0)):
            self.assertEqual(services.close_stale_days(self.today, employee=other), 0)

    def test_the_owner_report_says_the_day_was_closed_automatically(self):
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 18, 0)):
            summary = services.day_summary(self.today)
        row = next(r for r in summary["per_employee"] if r["employee_id"] == self.employee.id)
        self.assertTrue(row["auto_closed"])
        self.assertEqual(row["flag"], "Closed automatically")
        self.assertEqual(row["check_out"], "17:00")
        # A day the app ended is not somebody leaving eight hours early.
        self.assertEqual(row["left_early"], "")
        self.assertEqual(row["left_early_minutes"], 0)

    def test_the_persons_page_says_the_day_was_closed_automatically(self):
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 18, 0)):
            guide = services.day_guide(self.employee)
        self.assertEqual(guide["state"], "done")
        self.assertEqual(guide["big"]["label"], "Closed automatically")
        self.assertIn("closed automatically", guide["say"])
        self.assertIn({"action": "fix", "label": "Fix a punch"}, guide["links"])
        self.assertEqual(guide["punches"][-1]["label"], "Closed automatically")

    def test_the_check_out_nudge_appears_in_the_last_ten_minutes_only(self):
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 16, 49)):
            self.assertIsNone(services.day_guide(self.employee)["reminder"])
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 16, 51)):
            guide = services.day_guide(self.employee)
        self.assertEqual(guide["reminder"]["kind"], "shift_ending")
        # The one thing left to do is the big button while the nudge is up.
        self.assertEqual(guide["primary"]["kind"], AttendanceRecord.CHECK_OUT)

    def test_the_persons_own_check_out_replaces_the_automatic_one(self):
        self.close_at(18, 0)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 18, 5)):
            record, status, _ = services.record_punch(
                self.employee.id, AttendanceRecord.CHECK_OUT, 0.9)
        self.assertIsNone(status)
        self.assertEqual(record.source, AttendanceRecord.SOURCE_KIOSK)
        self.assertEqual(timezone.localtime(record.recorded_at), at(self.today, 18, 5))
        # The row the app wrote stays on the day, marked as replaced.
        self.assertTrue(self.check_outs().get(source=AttendanceRecord.SOURCE_AUTO).voided)

    def test_the_owner_can_still_fix_the_closed_day(self):
        self.close_at(18, 0)
        closed = self.check_outs().get()
        fix, problem = services.request_fix(self.employee, closed.id, FixRequest.WRONG_TIME)
        self.assertIsNone(problem)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 18, 30)):
            decided, problem = services.decide_fix(fix.id, True, fixed_time=dt.time(17, 0))
        self.assertIsNone(problem)
        self.assertEqual(decided.correction.kind, AttendanceRecord.CHECK_OUT)
        self.assertEqual(services.day_detail(self.employee, self.today)["check_out"], "17:00")


class VerifyTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.today = timezone.localdate()
        # Every scan below lands at 09:00 on a shift that started at 08:00, so the rules
        # under test are the same at any hour of the day.
        self.now = at(self.today, 9, 0)
        freeze_clock(self, self.now)
        set_schedule(self.today.weekday(), "08:00", "18:00", "13:00", "14:00", grace=0)
        self.employee, self.password = make_employee()
        self.match = {"match": True, "employee_id": self.employee.id, "name": "Sara Hassan", "score": 0.71}

    def verify(self, result, client=None):
        """A face match. It opens the panel and records nothing."""
        return scan_through(client or self.client, result)

    def punch(self, kind, client=None, confirm=False):
        """A face match, then the punch the person tapped."""
        return scan_through(client or self.client, self.match, kind=kind, confirm=confirm)

    def test_no_employees_enrolled(self):
        Employee.objects.all().delete()
        response = self.verify({"match": False, "reason": "no_employees", "score": 0.0})
        self.assertEqual(response.json()["reason"], "no_employees")

    def test_no_face_detected(self):
        response = self.verify({"match": False, "reason": "no_face", "score": 0.0})
        self.assertEqual(response.json()["reason"], "no_face")

    def test_a_matched_face_opens_the_panel_and_records_nothing(self):
        with mock.patch("attendance.views.face_client.verify", return_value=self.match):
            data = post_json(self.client, "/api/verify", {"frames": FRAMES}).json()
        self.assertTrue(data["match"])
        self.assertEqual(data["name"], "Sara Hassan")
        self.assertTrue(data["token"])
        self.assertEqual(data["panel"]["primary"]["kind"], AttendanceRecord.CHECK_IN)
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_the_person_chooses_the_check_in_and_then_the_check_out(self):
        first = self.punch("check_in").json()
        self.assertEqual(first["kind"], "check_in")
        AttendanceRecord.objects.update(recorded_at=timezone.now() - dt.timedelta(minutes=5))
        second = self.punch("check_out", confirm=True).json()
        self.assertEqual(second["kind"], "check_out")
        self.assertEqual(AttendanceRecord.objects.count(), 2)

    def test_a_second_check_in_is_refused_and_changes_nothing(self):
        self.punch("check_in")
        again = self.punch("check_in").json()
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "not_now")
        self.assertEqual(AttendanceRecord.objects.count(), 1)

    def test_deactivated_employee_is_reported_separately(self):
        self.employee.active = False
        self.employee.save()
        response = self.verify({**self.match, "score": 0.9})
        self.assertEqual(response.json()["reason"], "inactive")
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_face_service_down(self):
        with mock.patch("attendance.views.face_client.verify",
                        side_effect=face_client.FaceServiceError("unreachable")):
            response = post_json(self.client, "/api/verify", {"frames": FRAMES})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["reason"], "face_service_down")

    def test_arriving_ten_minutes_early_is_recorded_and_not_late(self):
        set_schedule(self.today.weekday(), "09:10", "18:00", grace=0)
        self.punch("check_in")
        record = AttendanceRecord.objects.get()
        self.assertEqual(record.kind, AttendanceRecord.CHECK_IN)
        self.assertFalse(record.is_late)
        self.assertEqual(record.late_minutes, 0)

    def test_arrival_after_the_grace_window_is_late(self):
        set_schedule(self.today.weekday(), "08:00", "18:00", grace=0)
        self.punch("check_in")
        record = AttendanceRecord.objects.get()
        self.assertTrue(record.is_late)
        self.assertEqual(record.late_minutes, 60)

    def test_four_punches_make_a_day_and_the_fifth_is_refused(self):
        set_schedule(self.today.weekday(), "08:00", "18:00", "13:00", "14:00", grace=0)

        def punch(kind, hour, minute, confirm=False):
            now = at(self.today, hour, minute)
            with mock.patch("attendance.services.timezone.now", return_value=now):
                return self.punch(kind, confirm=confirm).json()

        self.assertEqual(punch("check_in", 9, 0)["kind"], "check_in")
        self.assertEqual(punch("break_start", 13, 10)["kind"], "break_start")
        self.assertEqual(punch("break_end", 13, 40)["kind"], "break_end")
        self.assertEqual(punch("check_out", 17, 0, confirm=True)["kind"], "check_out")
        refused = punch("check_in", 17, 10)
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["reason"], "not_now")
        self.assertIn("already closed", refused["message"])
        self.assertEqual(AttendanceRecord.objects.count(), 4)

    def test_the_snapshot_is_written_onto_the_record(self):
        set_schedule(self.today.weekday(), "08:00", "16:00", "12:00", "12:30", grace=10)
        self.punch("check_in")
        record = AttendanceRecord.objects.get()
        self.assertEqual(record.shift_start, dt.time(8, 0))
        self.assertEqual(record.shift_end, dt.time(16, 0))
        self.assertEqual(record.break_start, dt.time(12, 0))
        self.assertEqual(record.grace_minutes, 10)

    def test_a_signed_in_employee_cannot_scan_for_someone_else(self):
        other, _ = make_employee("Omar Adel")
        self.client.post("/login", {"username": self.employee.username, "password": self.password})
        response = self.verify({"match": True, "employee_id": other.id, "name": "Omar Adel", "score": 0.9})
        self.assertEqual(response.json()["reason"], "not_you")
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_an_employee_scanning_their_own_face_is_recorded(self):
        self.client.post("/login", {"username": self.employee.username, "password": self.password})
        response = self.punch("check_in")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["kind"], "check_in")
        self.assertEqual(AttendanceRecord.objects.count(), 1)

    def test_employee_history_cannot_be_deleted(self):
        self.punch("check_in")
        self.assertEqual(AttendanceRecord.objects.count(), 1)
        with self.assertRaises(ProtectedError):
            self.employee.delete()


class SummaryTests(TestCase):
    def setUp(self):
        login_owner(self.client)
        self.sara = Employee.objects.create(name="Sara Hassan")
        self.omar = Employee.objects.create(name="Omar Adel")
        Employee.objects.create(name="Nour Samir", active=False)

    def test_summary_needs_login(self):
        self.assertEqual(Client().get("/api/admin/summary").status_code, 401)

    def test_absent_and_totals(self):
        # After check-in opens, so a missing scan really is an absence.
        freeze_clock(self, at(timezone.localdate(), 10, 0))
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

    def test_a_rest_day_is_never_absent(self):
        set_schedule(timezone.localdate().weekday(), "09:00", "17:00", working_day=False)
        data = self.client.get("/api/admin/summary").json()
        self.assertFalse(data["schedule"]["working_day"])
        self.assertEqual(data["schedule"]["shift"], "Rest day")
        self.assertEqual(data["totals"]["absent"], 0)
        self.assertEqual(data["absent"], [])
        self.assertTrue(all(row["rest_day"] for row in data["per_employee"]))

    def test_on_break_shows_in_the_day_log(self):
        AttendanceRecord.objects.create(employee=self.sara, kind="check_in",
                                        recorded_at=at(timezone.localdate(), 9, 0), score=0.8)
        AttendanceRecord.objects.create(employee=self.sara, kind="break_start",
                                        recorded_at=at(timezone.localdate(), 12, 0), score=0.8)
        row = self.client.get("/api/admin/summary").json()["per_employee"][0]
        self.assertTrue(row["on_break"])
        self.assertEqual(row["break_text"], "12:00 - now")
        self.assertEqual(self.client.get("/api/admin/summary").json()["totals"]["on_break"], 1)


class EmployeeToggleTests(TestCase):
    def setUp(self):
        login_owner(self.client)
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


class MyAttendanceTests(TestCase):
    """/me reads the session, so there is no employee id in the URL to change."""

    def setUp(self):
        self.client = Client()
        self.today = timezone.localdate()
        self.sara, self.sara_password = make_employee("Sara Hassan")
        self.omar, _ = make_employee("Omar Adel")
        self.client.post("/login", {"username": self.sara.username, "password": self.sara_password})

    def test_page_needs_a_signed_in_employee(self):
        response = Client().get("/me")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response["Location"])

    def test_page_shows_only_the_signed_in_employee(self):
        AttendanceRecord.objects.create(employee=self.omar, kind="check_in",
                                        recorded_at=at(self.today, 8, 0), score=0.9)
        response = self.client.get("/me")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sara Hassan")
        self.assertNotContains(response, "Omar Adel")

    def test_another_employees_id_in_the_url_changes_nothing(self):
        AttendanceRecord.objects.create(employee=self.omar, kind="check_in",
                                        recorded_at=at(self.today, 8, 0), score=0.9)
        response = self.client.get(f"/me?employee_id={self.omar.id}")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Omar Adel")

    def test_page_has_the_camera_controls(self):
        # The camera is not a separate card any more: a tap on the punch button opens it
        # inside the one card, so the page carries the frame and the script that fills it.
        response = self.client.get("/me")
        for fragment in ('id="calm-primary"', 'id="calm-camera"', 'id="video"',
                         'id="camera-status"', "js/scanner.js", "js/me.js"):
            self.assertContains(response, fragment)

    def test_a_day_is_read_from_the_snapshot_on_its_records(self):
        yesterday = self.today - dt.timedelta(days=1)
        AttendanceRecord.objects.create(
            employee=self.sara, kind="check_in", recorded_at=at(yesterday, 8, 0), score=0.9,
            shift_start=dt.time(8, 0), shift_end=dt.time(16, 0), grace_minutes=5,
        )
        set_schedule(self.today.weekday(), "10:00", "19:00")
        response = self.client.get("/me/week?day=" + yesterday.isoformat())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "08:00 - 16:00")
        # Jumping to a day marks it in the week.
        self.assertContains(response, "is-picked")
        self.assertContains(response, "You jumped here")

    def test_the_week_pages_back_to_the_first_recorded_day(self):
        first = (self.today.replace(day=1) - dt.timedelta(days=40)).replace(day=5)
        AttendanceRecord.objects.create(employee=self.sara, kind="check_in",
                                        recorded_at=at(first, 9, 0), score=0.8)
        summary = services.week_summary(self.sara)
        self.assertTrue(summary["can_go_back"])
        older = self.client.get("/me/week?week=" + summary["prev"])
        self.assertEqual(older.status_code, 200)
        # The week before the first recorded day cannot be reached.
        before = services.week_summary(self.sara, anchor=first - dt.timedelta(days=7))
        self.assertFalse(before["can_go_back"])

    def test_a_first_month_has_no_back_arrow(self):
        AttendanceRecord.objects.create(employee=self.sara, kind="check_in",
                                        recorded_at=at(self.today, 9, 0), score=0.8)
        summary = services.month_summary(self.sara)
        self.assertFalse(summary["can_go_back"])
        self.assertContains(self.client.get("/me/week"), "icon-btn disabled")

    def test_a_garbage_week_falls_back_to_this_week(self):
        response = self.client.get("/me/week?week=not-a-date")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(services.week_summary(self.sara)["week_start"],
                         services._week_start(self.today).isoformat())

    def test_a_rest_day_says_so_and_is_not_absent(self):
        set_schedule(self.today.weekday(), "09:00", "17:00", working_day=False)
        response = self.client.get("/me/week")
        self.assertContains(response, "Rest day")
        summary = services.month_summary(self.sara)
        today_row = summary["days"][0]
        self.assertTrue(today_row["is_today"])
        self.assertEqual(today_row["status"], "Rest day")
        self.assertEqual(today_row["status_kind"], "rest")

    def test_the_next_step_follows_the_scans(self):
        self.assertIn("check-in", services.employee_today(self.sara)["next_step"])
        AttendanceRecord.objects.create(employee=self.sara, kind="check_in",
                                        recorded_at=at(self.today, 9, 0), score=0.8)
        self.assertIn("check-out", services.employee_today(self.sara)["next_step"])
        AttendanceRecord.objects.create(employee=self.sara, kind="break_start",
                                        recorded_at=at(self.today, 12, 0), score=0.8)
        self.assertIn("ends your break", services.employee_today(self.sara)["next_step"])

    def test_the_live_panel_never_answers_with_an_empty_value(self):
        """The page repaints from this answer, so every row has something to show."""
        data = self.client.get("/api/me/today").json()
        self.assertEqual(data["break_taken"], "—")
        self.assertEqual(data["check_out"], "Not yet")
        self.assertEqual(data["net"], "0h 00m")
        AttendanceRecord.objects.create(employee=self.sara, kind="check_in",
                                        recorded_at=at(self.today, 9, 0), score=0.8)
        data = self.client.get("/api/me/today").json()
        self.assertEqual(data["check_in"], "09:00")
        self.assertEqual(data["check_out"], "Not yet")
        self.assertNotEqual(data["net"], "")

    def test_a_disabled_employee_is_signed_out(self):
        self.sara.active = False
        self.sara.save(update_fields=["active"])
        self.assertEqual(self.client.get("/me").status_code, 302)


class DayLogTests(TestCase):
    """Check-in, break, check-out and net hours, read back from the records."""

    def setUp(self):
        login_owner(self.client)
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
        self.scan("break_start", 13, 0)
        self.scan("break_end", 13, 30)
        self.scan("check_out", 17, 0)
        row = self.row()
        self.assertEqual(row["break_text"], "13:00 - 13:30")
        self.assertEqual(row["check_out"], "17:00")
        # 09:00-13:00 plus 13:30-17:00: the half hour break is the only part removed
        self.assertEqual(row["net"], "7h 30m")

    def test_a_skipped_break_is_not_deducted(self):
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "13:30")
        self.scan("check_in", 9, 0)
        self.scan("check_out", 17, 0)
        row = self.row()
        self.assertIsNone(row["break_text"])
        self.assertEqual(row["net"], "8h 00m")

    def test_a_day_with_no_break_scan_counts_in_full(self):
        self.scan("check_in", 9, 0)
        self.scan("check_out", 17, 0)
        row = self.row()
        self.assertIsNone(row["break_text"])
        self.assertEqual(row["net"], "8h 00m")

    def test_still_checked_in_has_no_check_out_and_counts_up_to_now(self):
        # Pinned to the afternoon: "two hours ago" has to stay inside today, or a suite run
        # just after midnight reads the record as yesterday's and the row comes back empty.
        freeze_clock(self, at(self.today, 15, 0))
        start = at(self.today, 13, 0)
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
                         'data-toggle="%d"' % self.sara.id, 'data-reset="%d"' % self.sara.id,
                         "Updated just now"):
            self.assertContains(response, fragment)

    def test_kiosk_page_has_the_camera_controls(self):
        response = self.client.get("/kiosk")
        self.assertEqual(response.status_code, 200)
        for fragment in ('id="start-camera"', 'id="stop-camera"', 'id="cam-chip"',
                         "js/scanner.js", "js/kiosk.js"):
            self.assertContains(response, fragment)


@override_settings(LIVENESS_ENABLED=True)
class TurnTests(TestCase):
    """A face only counts once the burst shows the head turning the way the page asked."""

    def setUp(self):
        self.client = Client()
        self.today = timezone.localdate()
        freeze_clock(self, at(self.today, 9, 0))
        set_schedule(self.today.weekday(), "08:00", "18:00", "13:00", "14:00", grace=0)
        self.employee, _ = make_employee()
        self.match = {"match": True, "employee_id": self.employee.id, "name": "Sara Hassan", "score": 0.9}

    def ask(self):
        with mock.patch("attendance.views.face_client.verify", return_value=self.match):
            data = post_json(self.client, "/api/verify", {"frames": FRAMES}).json()
        self.assertEqual(data["reason"], "turn_needed")
        return data

    def test_a_matched_face_is_asked_to_turn_and_nothing_is_written_yet(self):
        data = self.ask()
        self.assertIn(data["direction"], ("left", "right"))
        self.assertTrue(data["token"])
        self.assertIn(data["direction"], data["message"])
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_the_direction_is_drawn_at_random_and_both_happen(self):
        seen = {self.ask()["direction"] for _ in range(40)}
        self.assertEqual(seen, {"left", "right"})

    def test_a_stranger_is_not_asked_to_turn(self):
        with mock.patch("attendance.views.face_client.verify",
                        return_value={"match": False, "reason": "no_match", "score": 0.2}), \
             mock.patch("attendance.views.face_client.turn") as turn:
            response = post_json(self.client, "/api/verify", {"frames": FRAMES})
        self.assertEqual(response.json()["reason"], "no_match")
        self.assertNotIn("token", response.json())
        turn.assert_not_called()

    def test_a_burst_is_required(self):
        self.assertEqual(post_json(self.client, "/api/verify", {"image_b64": "AAAA"}).status_code, 400)
        self.assertEqual(post_json(self.client, "/api/verify", {"frames": ["AAAA"]}).status_code, 400)
        self.assertEqual(post_json(self.client, "/api/verify", {"frames": []}).status_code, 400)

    def test_a_still_photo_that_does_not_turn_records_nothing(self):
        data = self.ask()
        with mock.patch("attendance.views.face_client.turn", return_value={
                "turn": False, "reason": "not_turned", "seen": 16, "frames": 16,
                "best_turn": 0.08, "needed": 0.5, "other_way": 0.05}):
            watched = post_json(self.client, "/api/turn", {"token": data["token"], "frames": FRAMES})
        self.assertEqual(watched.status_code, 200)
        body = watched.json()
        self.assertFalse(body["turn"])
        self.assertEqual(body["reason"], "not_turned")
        self.assertIn("0.08", body["note"])
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_a_turn_lets_the_scan_through(self):
        data = self.ask()
        with mock.patch("attendance.views.face_client.turn", return_value={
                "turn": True, "seen": 16, "best_turn": 0.9, "needed": 0.5}):
            watched = post_json(self.client, "/api/turn", {"token": data["token"], "frames": FRAMES}).json()
        self.assertTrue(watched["turn"])
        recorded = post_json(self.client, "/api/punch", {"token": watched["token"], "kind": "check_in"})
        self.assertEqual(recorded.json()["kind"], "check_in")
        self.assertEqual(AttendanceRecord.objects.count(), 1)

    def test_the_challenge_token_cannot_record_without_the_turn(self):
        data = self.ask()
        refused = post_json(self.client, "/api/punch", {"token": data["token"], "kind": "check_in"})
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_the_direction_the_page_was_given_reaches_the_face_service(self):
        data = self.ask()
        with mock.patch("attendance.views.face_client.turn", return_value={"turn": True}) as turn:
            post_json(self.client, "/api/turn", {"token": data["token"], "frames": FRAMES, "gap_ms": 75})
        self.assertEqual(turn.call_args[0][1], data["direction"])
        self.assertEqual(turn.call_args[0][2], 75)

    def test_a_rest_day_records_nothing(self):
        set_schedule(self.today.weekday(), "08:00", "18:00", "13:00", "14:00", grace=0, working_day=False)
        response = scan_through(self.client, self.match)
        self.assertEqual(response.json()["reason"], "rest_day")
        self.assertIn("rest day", response.json()["message"])
        self.assertEqual(AttendanceRecord.objects.count(), 0)


class LeaveTests(TestCase):
    def setUp(self):
        self.owner = Client()
        login_owner(self.owner)
        self.employee_client = Client()
        self.today = timezone.localdate()
        self.tomorrow = self.today + dt.timedelta(days=1)
        self.sara, self.password = make_employee("Sara Hassan")
        self.employee_client.post("/login", {"username": self.sara.username, "password": self.password})

    def ask(self, day, note=""):
        return post_json(self.employee_client, "/api/leave", {"day": day.isoformat(), "note": note})

    def decide(self, leave_id, decision):
        return post_json(self.owner, f"/api/leave/{leave_id}/decide", {"decision": decision})

    def test_an_employee_asks_and_the_owner_approves(self):
        response = self.ask(self.tomorrow, "family")
        self.assertEqual(response.status_code, 200)
        leave = LeaveRequest.objects.get()
        self.assertEqual(leave.status, LeaveRequest.PENDING)
        self.assertEqual(leave.note, "family")
        self.assertEqual(self.decide(leave.id, "approve").status_code, 200)
        leave.refresh_from_db()
        self.assertEqual(leave.status, LeaveRequest.APPROVED)
        self.assertIsNotNone(leave.decided_at)

    def test_an_approved_day_is_never_absent(self):
        LeaveRequest.objects.create(employee=self.sara, day=self.today, status=LeaveRequest.APPROVED)
        data = self.owner.get("/api/admin/summary").json()
        self.assertEqual(data["absent"], [])
        self.assertEqual(data["totals"]["absent"], 0)
        row = data["per_employee"][0]
        self.assertTrue(row["on_leave"])
        summary = services.month_summary(self.sara)
        self.assertEqual(summary["days"][0]["status"], "On leave")
        self.assertEqual(summary["days"][0]["status_kind"], "leave")
        self.assertEqual(summary["totals"]["leave"], 1)

    def test_a_rejected_day_is_absent_again(self):
        freeze_clock(self, at(self.today, 10, 0))
        leave = LeaveRequest.objects.create(employee=self.sara, day=self.today, status=LeaveRequest.APPROVED)
        LeaveRequest.objects.filter(id=leave.id).update(status=LeaveRequest.REJECTED)
        data = self.owner.get("/api/admin/summary").json()
        self.assertEqual([row["name"] for row in data["absent"]], ["Sara Hassan"])
        summary = services.month_summary(self.sara)
        self.assertEqual(summary["days"][0]["status_kind"], "absent")
        self.assertEqual(summary["totals"]["leave"], 0)

    def test_a_pending_day_is_still_absent(self):
        freeze_clock(self, at(self.today, 10, 0))
        LeaveRequest.objects.create(employee=self.sara, day=self.today, status=LeaveRequest.PENDING)
        data = self.owner.get("/api/admin/summary").json()
        self.assertEqual([row["name"] for row in data["absent"]], ["Sara Hassan"])

    def test_asking_twice_for_the_same_day_is_refused(self):
        self.assertEqual(self.ask(self.tomorrow).status_code, 200)
        second = self.ask(self.tomorrow)
        self.assertEqual(second.status_code, 400)
        self.assertIn("waiting", second.json()["message"])

    def test_a_past_day_cannot_be_asked_for(self):
        response = self.ask(self.today - dt.timedelta(days=1))
        self.assertEqual(response.status_code, 400)

    def test_a_day_already_worked_cannot_be_asked_for(self):
        AttendanceRecord.objects.create(employee=self.sara, kind="check_in",
                                        recorded_at=at(self.today, 9, 0), score=0.8)
        self.assertEqual(self.ask(self.today).status_code, 400)

    def test_a_rest_day_needs_no_request(self):
        set_schedule(self.tomorrow.weekday(), "09:00", "17:00", working_day=False)
        response = self.ask(self.tomorrow)
        self.assertEqual(response.status_code, 400)
        self.assertIn("rest day", response.json()["message"])

    def test_only_the_owner_can_decide(self):
        leave = LeaveRequest.objects.create(employee=self.sara, day=self.tomorrow)
        self.assertEqual(post_json(self.employee_client, f"/api/leave/{leave.id}/decide",
                                   {"decision": "approve"}).status_code, 401)
        self.assertEqual(post_json(Client(), f"/api/leave/{leave.id}/decide",
                                   {"decision": "approve"}).status_code, 401)

    def test_an_answered_request_is_not_answered_twice(self):
        leave = LeaveRequest.objects.create(employee=self.sara, day=self.tomorrow,
                                            status=LeaveRequest.APPROVED)
        response = self.decide(leave.id, "reject")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], LeaveRequest.APPROVED)

    def test_the_employee_sees_only_their_own_requests(self):
        other, _ = make_employee("Omar Adel")
        LeaveRequest.objects.create(employee=other, day=self.tomorrow, note="omar only")
        LeaveRequest.objects.create(employee=self.sara, day=self.tomorrow, note="sara only")
        page = self.employee_client.get("/me/days-off")
        self.assertContains(page, "sara only")
        self.assertNotContains(page, "omar only")


class LeaveEditTests(TestCase):
    """A waiting request can be changed or taken back; an answered one is a record."""

    def setUp(self):
        self.owner = Client()
        login_owner(self.owner)
        self.today = timezone.localdate()
        self.tomorrow = self.today + dt.timedelta(days=1)
        self.later = self.today + dt.timedelta(days=2)
        # The days the tests move requests onto have to be working days, whatever weekday
        # the suite happens to run on.
        for offset in (1, 2, 3):
            set_schedule((self.today + dt.timedelta(days=offset)).weekday(), "09:00", "17:00")
        self.sara, self.password = make_employee("Sara Hassan")
        self.karim, _ = make_employee("Karim Mostafa")
        self.client = Client()
        self.client.post("/login", {"username": self.sara.username, "password": self.password})

    def ask(self, day=None, note="Dentist"):
        response = post_json(self.client, "/api/leave",
                             {"day": (day or self.tomorrow).isoformat(), "note": note})
        self.assertTrue(response.json().get("ok"), response.content)
        return response.json()["id"]

    def test_a_waiting_request_can_be_moved_to_another_day(self):
        leave_id = self.ask()
        response = post_json(self.client, "/api/leave/%d/edit" % leave_id,
                             {"day": self.later.isoformat(), "note": "Wedding"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], LeaveRequest.PENDING)
        self.assertEqual(body["day"], self.later.isoformat())
        self.assertIn("Wedding", body["meta"])
        leave = LeaveRequest.objects.get(id=leave_id)
        self.assertEqual(leave.day, self.later)
        self.assertEqual(leave.note, "Wedding")
        self.assertEqual(LeaveRequest.objects.count(), 1)

    def test_a_day_that_is_already_asked_for_cannot_be_edited_onto(self):
        first = self.ask()
        self.ask(self.later, "Wedding")
        response = post_json(self.client, "/api/leave/%d/edit" % first,
                             {"day": self.later.isoformat()})
        self.assertEqual(response.status_code, 400)
        self.assertIn("already have a request", response.json()["message"])
        self.assertEqual(LeaveRequest.objects.get(id=first).day, self.tomorrow)

    def test_an_answered_request_cannot_be_changed_or_cancelled(self):
        leave = LeaveRequest.objects.create(employee=self.sara, day=self.tomorrow, status=LeaveRequest.APPROVED)
        edited = post_json(self.client, "/api/leave/%d/edit" % leave.id, {"day": self.later.isoformat()})
        self.assertEqual(edited.status_code, 400)
        self.assertIn("still waiting", edited.json()["message"])
        cancelled = post_json(self.client, "/api/leave/%d/withdraw" % leave.id, {})
        self.assertEqual(cancelled.status_code, 400)
        leave.refresh_from_db()
        self.assertEqual(leave.status, LeaveRequest.APPROVED)
        self.assertEqual(leave.day, self.tomorrow)

    def test_a_withdrawn_request_cannot_be_changed(self):
        leave_id = self.ask()
        self.assertEqual(post_json(self.client, "/api/leave/%d/withdraw" % leave_id, {}).status_code, 200)
        again = post_json(self.client, "/api/leave/%d/edit" % leave_id, {"day": self.later.isoformat()})
        self.assertEqual(again.status_code, 400)
        self.assertEqual(LeaveRequest.objects.get(id=leave_id).day, self.tomorrow)

    def test_another_employees_request_cannot_be_touched(self):
        theirs = LeaveRequest.objects.create(employee=self.karim, day=self.tomorrow, note="Mine")
        edited = post_json(self.client, "/api/leave/%d/edit" % theirs.id, {"day": self.later.isoformat()})
        self.assertEqual(edited.status_code, 404)
        cancelled = post_json(self.client, "/api/leave/%d/withdraw" % theirs.id, {})
        self.assertEqual(cancelled.status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.day, self.tomorrow)
        self.assertEqual(theirs.status, LeaveRequest.PENDING)

    def test_cancelling_keeps_the_day_on_the_books_as_withdrawn(self):
        leave_id = self.ask()
        response = post_json(self.client, "/api/leave/%d/withdraw" % leave_id, {})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], LeaveRequest.WITHDRAWN)
        self.assertEqual(response.json()["status_label"], "Withdrawn")
        leave = LeaveRequest.objects.get(id=leave_id)
        self.assertEqual(leave.status, LeaveRequest.WITHDRAWN)
        self.assertIsNotNone(leave.decided_at)
        dashboard = self.owner.get("/admin").content.decode()
        self.assertIn("Withdrawn", dashboard)
        self.assertIn("Sara Hassan", dashboard)

    def test_a_withdrawn_request_cannot_be_approved(self):
        leave_id = self.ask()
        post_json(self.client, "/api/leave/%d/withdraw" % leave_id, {})
        decided = post_json(self.owner, "/api/leave/%d/decide" % leave_id, {"decision": "approve"})
        self.assertEqual(decided.json()["status"], LeaveRequest.WITHDRAWN)
        self.assertEqual(LeaveRequest.objects.get(id=leave_id).status, LeaveRequest.WITHDRAWN)

    def test_the_page_offers_edit_and_cancel_only_on_waiting_requests(self):
        self.ask()
        LeaveRequest.objects.create(employee=self.sara, day=self.later, status=LeaveRequest.APPROVED)
        page = self.client.get("/me/days-off").content.decode()
        self.assertEqual(page.count('data-edit="'), 1)
        self.assertEqual(page.count('data-cancel="'), 1)

    def test_editing_needs_the_employee_session(self):
        leave_id = self.ask()
        anonymous = Client()
        response = post_json(anonymous, "/api/leave/%d/edit" % leave_id, {"day": self.later.isoformat()})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "unauthorized")
        self.assertEqual(LeaveRequest.objects.get(id=leave_id).day, self.tomorrow)


class ApprovedLeaveShowsTests(TestCase):
    """An approved day is leave everywhere: the employee's month and the owner's day."""

    def setUp(self):
        self.today = timezone.localdate()
        freeze_clock(self, at(self.today, 10, 0))
        set_schedule(self.today.weekday(), "09:00", "17:00")
        self.owner = Client()
        login_owner(self.owner)
        self.sara, self.password = make_employee("Sara Hassan")
        self.client = Client()
        self.client.post("/login", {"username": self.sara.username, "password": self.password})
        self.leave = LeaveRequest.objects.create(
            employee=self.sara, day=self.today, status=LeaveRequest.APPROVED, note="Family matter")

    def test_the_employee_month_view_shows_the_day_as_leave(self):
        summary = services.month_summary(self.sara)
        row = [d for d in summary["days"] if d["date"] == self.today.isoformat()][0]
        self.assertEqual(row["status"], "On leave")
        self.assertEqual(row["status_kind"], "leave")
        self.assertEqual(summary["totals"]["leave"], 1)
        self.assertEqual(summary["totals"]["absent"], 0)
        page = self.client.get("/me/week").content.decode()
        self.assertIn("badge-leave", page)
        self.assertIn("On leave", page)

    def test_the_owners_day_shows_the_employee_on_leave_not_absent(self):
        data = self.owner.get("/api/admin/summary").json()
        self.assertEqual(data["absent"], [])
        self.assertEqual(data["totals"]["absent"], 0)
        row = [r for r in data["per_employee"] if r["name"] == "Sara Hassan"][0]
        self.assertTrue(row["on_leave"])
        page = self.owner.get("/admin").content.decode()
        self.assertIn("On leave", page)

    def test_the_owners_month_view_of_a_removed_employee_shows_leave(self):
        Employee.objects.filter(id=self.sara.id).update(deleted_at=timezone.now())
        page = self.owner.get("/admin/archive/%d" % self.sara.id).content.decode()
        self.assertIn("On leave", page)


class OvertimeTests(TestCase):
    def setUp(self):
        login_owner(self.client)
        self.sara = Employee.objects.create(name="Sara Hassan")
        self.today = timezone.localdate()
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "13:30")

    def scan(self, kind, hour, minute):
        return AttendanceRecord.objects.create(
            employee=self.sara, kind=kind, recorded_at=at(self.today, hour, minute), score=0.8,
            shift_start=dt.time(9, 0), shift_end=dt.time(17, 0),
            break_start=dt.time(13, 0), break_end=dt.time(13, 30), grace_minutes=0,
        )

    def row(self):
        return self.client.get("/api/admin/summary").json()["per_employee"][0]

    def test_hours_after_the_shift_end_are_overtime(self):
        self.scan("check_in", 9, 0)
        self.scan("check_out", 18, 30)
        row = self.row()
        self.assertEqual(row["net"], "9h 30m")
        self.assertEqual(row["overtime"], "1h 30m")
        self.assertEqual(row["overtime_seconds"], 5400)

    def test_a_day_that_ends_on_time_has_no_overtime(self):
        self.scan("check_in", 9, 0)
        self.scan("check_out", 17, 0)
        row = self.row()
        self.assertIsNone(row["overtime"])
        self.assertEqual(row["overtime_seconds"], 0)

    def test_overtime_starts_at_the_shift_end_not_at_the_break(self):
        self.scan("check_in", 9, 0)
        self.scan("break_start", 13, 0)
        self.scan("break_end", 13, 30)
        self.scan("check_out", 17, 30)
        row = self.row()
        self.assertEqual(row["net"], "8h 00m")
        self.assertEqual(row["overtime"], "0h 30m")

    def test_the_month_shows_overtime_on_its_own(self):
        self.scan("check_in", 9, 0)
        self.scan("check_out", 18, 0)
        summary = services.month_summary(self.sara)
        self.assertEqual(summary["days"][0]["overtime"], "1h 00m")
        self.assertEqual(summary["totals"]["overtime"], "1h 00m")

    def test_an_old_day_keeps_the_shift_end_it_was_measured_against(self):
        self.scan("check_in", 9, 0)
        self.scan("check_out", 18, 0)
        set_schedule(self.today.weekday(), "09:00", "20:00")
        self.assertEqual(self.row()["overtime"], "1h 00m")


class SessionSeparationTests(TestCase):
    """An owner and an employee can be signed in on one browser at the same time.

    The employee identity is its own signed cookie, so signing in as one no longer
    destroys the other, and My attendance's sign-out leaves the dashboard alone.
    """

    def setUp(self):
        self.client = Client()
        self.today = timezone.localdate()
        self.sara, self.password = make_employee("Sara Hassan")

    def employee_in(self):
        return self.client.post("/login", {"username": self.sara.username, "password": self.password})

    def leave_day(self):
        return (self.today + dt.timedelta(days=3)).isoformat()

    def test_signing_in_as_an_employee_keeps_the_owner_signed_in(self):
        login_owner(self.client)
        self.assertEqual(self.client.get("/admin").status_code, 200)
        self.employee_in()
        self.assertEqual(self.client.get("/admin").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/summary").status_code, 200)
        self.assertEqual(self.client.get("/me").status_code, 200)

    def test_signing_in_as_the_owner_keeps_the_employee_signed_in(self):
        self.employee_in()
        login_owner(self.client)
        self.assertEqual(self.client.get("/me").status_code, 200)
        self.assertEqual(self.client.get("/admin").status_code, 200)

    def test_a_leave_request_still_works_after_the_owner_signs_in(self):
        self.employee_in()
        login_owner(self.client)
        response = post_json(self.client, "/api/leave", {"day": self.leave_day(), "note": "family"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(LeaveRequest.objects.filter(employee=self.sara).count(), 1)

    def test_the_leave_api_answers_json_instead_of_a_login_page(self):
        response = post_json(self.client, "/api/leave", {"day": self.leave_day()})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "unauthorized")

    def test_employee_sign_out_clears_only_the_employee(self):
        login_owner(self.client)
        self.employee_in()
        self.assertEqual(self.client.get("/me").status_code, 200)
        self.assertEqual(self.client.post("/logout").status_code, 302)
        self.assertEqual(self.client.get("/me").status_code, 302)
        self.assertEqual(self.client.get("/admin").status_code, 200)

    def test_the_employee_cookie_is_signed_private_and_ages_out(self):
        self.employee_in()
        cookie = self.client.cookies[EMPLOYEE_COOKIE]
        self.assertTrue(cookie.value)
        self.assertEqual(int(cookie["max-age"]), settings.SESSION_COOKIE_AGE)
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")

    def test_a_tampered_employee_cookie_signs_nobody_in(self):
        self.employee_in()
        self.client.cookies[EMPLOYEE_COOKIE] = "8:forged"
        self.assertEqual(self.client.get("/me").status_code, 302)


class NotStartedDayTests(TestCase):
    """A day that has not reached check-in is not an absence.

    At 07:00 with a 09:00 shift and check-in opening at 08:30, nobody has missed
    anything: the day reads "Not started" instead of "Absent", and it is not counted in
    the Absent total or in the "has not arrived" notifications.
    """

    def setUp(self):
        login_owner(self.client)
        self.today = timezone.localdate()
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00", grace=0)
        self.sara, self.password = make_employee("Sara Hassan")

    def test_before_the_shift_the_day_is_not_started(self):
        freeze_clock(self, at(self.today, 7, 0))
        row = services.month_summary(self.sara)["days"][0]
        self.assertEqual(row["status"], "Not started")
        self.assertEqual(row["status_kind"], "muted")

    def test_a_minute_before_check_in_opens_is_still_not_started(self):
        freeze_clock(self, at(self.today, 8, 29))
        self.assertEqual(services.month_summary(self.sara)["days"][0]["status"], "Not started")

    def test_once_check_in_opens_an_empty_day_is_absent(self):
        freeze_clock(self, at(self.today, 8, 30))
        row = services.month_summary(self.sara)["days"][0]
        self.assertEqual(row["status"], "Absent")
        self.assertEqual(row["status_kind"], "absent")

    def test_the_dashboard_does_not_count_it_absent(self):
        freeze_clock(self, at(self.today, 7, 0))
        data = self.client.get("/api/admin/summary").json()
        self.assertEqual(data["totals"]["absent"], 0)
        self.assertEqual(data["absent"], [])
        self.assertTrue(data["per_employee"][0]["waiting"])
        self.assertFalse([n for n in data["notifications"] if "has not arrived" in n["title"]])

    def test_the_dashboard_page_says_not_started_before_the_first_repaint(self):
        freeze_clock(self, at(self.today, 7, 0))
        response = self.client.get("/admin")
        self.assertContains(response, "Not started")
        self.assertContains(response, 'data-stat="absent">0<')

    def test_the_employee_page_says_not_started(self):
        freeze_clock(self, at(self.today, 7, 0))
        client = Client()
        client.post("/login", {"username": self.sara.username, "password": self.password})
        response = client.get("/me")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "You have not checked in yet")

    def test_a_scan_later_in_the_day_still_reads_normally(self):
        freeze_clock(self, at(self.today, 9, 5))
        AttendanceRecord.objects.create(employee=self.sara, kind="check_in",
                                        recorded_at=at(self.today, 9, 0), score=0.9)
        row = services.month_summary(self.sara)["days"][0]
        self.assertNotEqual(row["status"], "Not started")


class NotificationTests(TestCase):
    def setUp(self):
        login_owner(self.client)
        self.sara = Employee.objects.create(name="Sara Hassan")
        self.omar = Employee.objects.create(name="Omar Adel")
        self.today = timezone.localdate()

    def titles(self):
        return [note["title"] for note in self.client.get("/api/admin/summary").json()["notifications"]]

    def test_a_late_arrival_is_notified(self):
        set_schedule(self.today.weekday(), "09:00", "17:00", grace=10)
        AttendanceRecord.objects.create(employee=self.sara, kind="check_in",
                                        recorded_at=at(self.today, 9, 40), score=0.8,
                                        is_late=True, late_minutes=30)
        self.assertIn("Sara Hassan arrived late", self.titles())

    def test_an_absence_is_notified(self):
        freeze_clock(self, at(self.today, 10, 0))
        self.assertIn("Omar Adel has not arrived", self.titles())

    def test_a_pending_leave_request_is_notified(self):
        LeaveRequest.objects.create(employee=self.sara, day=self.today + dt.timedelta(days=2))
        self.assertIn("1 leave request waiting", self.titles())

    def test_the_dashboard_renders_the_new_cards(self):
        response = self.client.get("/admin")
        for fragment in ("Notifications", "Leave requests", "Overtime"):
            self.assertContains(response, fragment)


class EmployeeArchiveTests(TestCase):
    """Rename, delete and the archive: the account goes, the history stays."""

    def setUp(self):
        self.client = Client()
        login_owner(self.client)
        self.today = timezone.localdate()
        self.employee, self.password = make_employee("Sara Hassan")
        self.username = self.employee.username
        AttendanceRecord.objects.create(employee=self.employee, kind="check_in",
                                        recorded_at=at(self.today, 8, 0), score=0.9)
        AttendanceRecord.objects.create(employee=self.employee, kind="check_out",
                                        recorded_at=at(self.today, 17, 0), score=0.9)

    def test_rename_changes_the_name_and_keeps_the_history(self):
        response = post_json(self.client, f"/api/employees/{self.employee.id}/rename", {"name": "Sara Hassan Ali"})
        self.assertEqual(response.status_code, 200)
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.name, "Sara Hassan Ali")
        self.assertEqual(AttendanceRecord.objects.filter(employee=self.employee).count(), 2)
        summary = self.client.get("/api/admin/summary").json()
        self.assertIn("Sara Hassan Ali", [row["name"] for row in summary["per_employee"]])

    def test_rename_needs_a_name_and_the_owner(self):
        self.assertEqual(
            post_json(self.client, f"/api/employees/{self.employee.id}/rename", {"name": "   "}).status_code, 400)
        self.assertEqual(
            post_json(Client(), f"/api/employees/{self.employee.id}/rename", {"name": "X"}).status_code, 401)

    def test_delete_closes_the_account_and_keeps_the_history(self):
        response = post_json(self.client, f"/api/employees/{self.employee.id}/delete", {})
        self.assertEqual(response.status_code, 200)
        self.employee.refresh_from_db()
        self.assertIsNotNone(self.employee.deleted_at)
        self.assertFalse(self.employee.active)
        self.assertIsNone(self.employee.username)
        self.assertEqual(AttendanceRecord.objects.filter(employee=self.employee).count(), 2)

    def test_a_removed_employee_cannot_sign_in(self):
        post_json(self.client, f"/api/employees/{self.employee.id}/delete", {})
        response = Client().post("/login", {"username": self.username, "password": self.password})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No employee has that username.")

    def test_a_removed_employee_leaves_the_list_and_the_dashboard(self):
        post_json(self.client, f"/api/employees/{self.employee.id}/delete", {})
        rows = self.client.get("/api/employees").json()["employees"]
        self.assertNotIn(self.employee.id, [row["id"] for row in rows])
        # Neither today, where they have records, nor a day with none.
        for day in (self.today.isoformat(), (self.today - dt.timedelta(days=1)).isoformat()):
            summary = self.client.get(f"/api/admin/summary?date={day}").json()
            self.assertNotIn(self.employee.id, [row["employee_id"] for row in summary["per_employee"]])

    def test_the_archive_lists_them_and_opens_their_history(self):
        post_json(self.client, f"/api/employees/{self.employee.id}/delete", {})
        page = self.client.get("/admin/archive")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Sara Hassan")
        detail = self.client.get(f"/admin/archive/{self.employee.id}")
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "Sara Hassan")
        self.assertContains(detail, "08:00")
        self.assertContains(detail, "17:00")

    def test_an_active_employee_is_not_in_the_archive(self):
        self.assertNotContains(self.client.get("/admin/archive"), "Sara Hassan")

    def test_the_archive_needs_the_owner(self):
        self.assertEqual(Client().get("/admin/archive").status_code, 302)
        self.assertEqual(post_json(Client(), f"/api/employees/{self.employee.id}/delete", {}).status_code, 401)


class NotStartedTests(TestCase):
    """A working day before the account existed is not an absence."""

    def setUp(self):
        self.client = Client()
        login_owner(self.client)
        self.today = timezone.localdate()

    def make_hire(self, name, created_on):
        employee, password = make_employee(name)
        Employee.objects.filter(pk=employee.pk).update(
            created_at=timezone.make_aware(dt.datetime.combine(created_on, dt.time(9, 0)))
        )
        employee.refresh_from_db()
        return employee, password

    def test_days_before_the_account_existed_are_not_absent(self):
        employee, _ = self.make_hire("New Hire", self.today)
        summary = services.month_summary(employee)
        earlier = [r for r in summary["days"]
                   if r["date"] < self.today.isoformat() and r["status_kind"] != "rest"]
        self.assertTrue(earlier)
        for row in earlier:
            self.assertEqual(row["status"], "Not yet started")
        # Only the day the account exists can be an absence.
        self.assertEqual(summary["totals"]["absent"], 1 if summary["days"][0]["status_kind"] == "absent" else 0)

    def test_absences_from_the_created_date_onward_are_kept(self):
        created = dt.date(2026, 11, 10)
        employee, _ = self.make_hire("Old Hire", created)
        summary = services.month_summary(employee, 2026, 11)
        earlier = [r for r in summary["days"] if r["date"] < created.isoformat() and r["status_kind"] != "rest"]
        later = [r for r in summary["days"] if r["date"] >= created.isoformat() and r["status_kind"] != "rest"]
        self.assertTrue(earlier)
        self.assertTrue(later)
        self.assertTrue(all(r["status"] == "Not yet started" for r in earlier))
        self.assertTrue(all(r["status"] == "Absent" for r in later))

    def test_a_scan_on_a_day_before_the_account_is_still_shown(self):
        employee, _ = self.make_hire("New Hire", self.today)
        yesterday = self.today - dt.timedelta(days=1)
        AttendanceRecord.objects.create(employee=employee, kind="check_in",
                                        recorded_at=at(yesterday, 8, 0), score=0.9)
        summary = services.month_summary(employee)
        row = next(r for r in summary["days"] if r["date"] == yesterday.isoformat())
        self.assertNotEqual(row["status"], "Not yet started")

    def test_the_dashboard_does_not_count_them_absent_before_they_existed(self):
        yesterday = self.today - dt.timedelta(days=1)
        new_hire, _ = self.make_hire("New Hire", self.today)
        old_hire, _ = self.make_hire("Old Hire", self.today - dt.timedelta(days=10))
        data = self.client.get(f"/api/admin/summary?date={yesterday.isoformat()}").json()
        absent_ids = [row["employee_id"] for row in data["absent"]]
        self.assertNotIn(new_hire.id, absent_ids)
        if services.schedule_payload(yesterday)["working_day"]:
            self.assertIn(old_hire.id, absent_ids)
            self.assertEqual(data["totals"]["absent"], len(absent_ids))

    def test_the_dashboard_row_says_not_yet_started(self):
        yesterday = self.today - dt.timedelta(days=1)
        new_hire, _ = self.make_hire("New Hire", self.today)
        data = self.client.get(f"/api/admin/summary?date={yesterday.isoformat()}").json()
        row = next(r for r in data["per_employee"] if r["employee_id"] == new_hire.id)
        self.assertTrue(row["not_started"])

    def test_the_employee_page_shows_not_yet_started(self):
        employee, password = self.make_hire("New Hire", self.today)
        client = Client()
        client.post("/login", {"username": employee.username, "password": password})
        self.assertContains(client.get("/me"), "You have not checked in yet")

    def test_the_archive_month_view_shows_not_yet_started(self):
        employee, _ = self.make_hire("Gone Soon", self.today)
        AttendanceRecord.objects.create(employee=employee, kind="check_in",
                                        recorded_at=at(self.today, 8, 0), score=0.9)
        post_json(self.client, f"/api/employees/{employee.id}/delete", {})
        self.assertContains(self.client.get(f"/admin/archive/{employee.id}"), "Not yet started")


class LivenessSwitchTests(TestCase):
    """LIVENESS=off: the face match alone records, the way the app worked before the turn."""

    def setUp(self):
        self.client = Client()
        self.today = timezone.localdate()
        freeze_clock(self, at(self.today, 9, 0))
        set_schedule(self.today.weekday(), "08:00", "18:00", "13:00", "14:00", grace=0)
        self.employee, _ = make_employee()
        self.match = {"match": True, "employee_id": self.employee.id, "name": "Sara Hassan", "score": 0.9}

    def scan(self):
        with mock.patch("attendance.views.face_client.verify", return_value=self.match), \
             mock.patch("attendance.views.face_client.turn") as turn:
            response = post_json(self.client, "/api/verify", {"frames": FRAMES})
        return response, turn

    def test_the_default_is_off(self):
        self.assertFalse(settings.LIVENESS_ENABLED)

    @override_settings(LIVENESS_ENABLED=False)
    def test_off_opens_the_panel_on_the_match_alone_and_records_nothing(self):
        response, turn = self.scan()
        body = response.json()
        self.assertTrue(body["match"])
        self.assertIn("panel", body)
        self.assertTrue(body["token"])
        self.assertNotIn("direction", body)
        turn.assert_not_called()
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    @override_settings(LIVENESS_ENABLED=True)
    def test_on_asks_for_the_turn_and_writes_nothing_yet(self):
        response, turn = self.scan()
        self.assertEqual(response.json()["reason"], "turn_needed")
        self.assertIn(response.json()["direction"], ("left", "right"))
        turn.assert_not_called()
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    @override_settings(LIVENESS_ENABLED=False)
    def test_no_page_mentions_a_turn_when_it_is_off(self):
        kiosk = self.client.get("/kiosk").content.decode()
        self.assertNotIn("Turn your head", kiosk)
        self.assertIn("Nothing is recorded until you choose a punch and tap it.", kiosk)
        self.client.post("/login", {"username": self.employee.username,
                                    "password": "sara-test-pass"})
        me = self.client.get("/me").content.decode()
        self.assertNotIn("Turn your head", me)

    @override_settings(LIVENESS_ENABLED=True)
    def test_the_kiosk_asks_for_the_turn_when_it_is_on(self):
        # The ask itself comes from the scan, in words the page keeps; the page must not
        # promise that a scan records on its own.
        source = (pathlib.Path(settings.BASE_DIR).parent / "web" / "attendance" / "static"
                  / "js" / "kiosk.js").read_text()
        self.assertIn("Turn your head to your", source)

    @override_settings(LIVENESS_ENABLED=False)
    def test_health_reports_the_mode(self):
        self.assertEqual(self.client.get("/health").json()["liveness"], "off")


@override_settings(LIVENESS_ENABLED=True)
class TurnWatchTests(TestCase):
    """The two-step path: the face matched, the burst did not show the turn, the person retries.

    Judging the turn is its own request so the page can say "Turn seen, checking..." the
    moment it lands, and so a missed turn can invite another try instead of repeating one
    prompt forever. Nothing is written until the person chooses a punch.
    """

    def setUp(self):
        self.client = Client()
        self.today = timezone.localdate()
        freeze_clock(self, at(self.today, 9, 0))
        set_schedule(self.today.weekday(), "08:00", "18:00", "13:00", "14:00", grace=0)
        self.employee, _ = make_employee()
        self.match = {"match": True, "employee_id": self.employee.id, "name": "Sara Hassan", "score": 0.9}

    def ask(self):
        with mock.patch("attendance.views.face_client.verify", return_value=self.match):
            data = post_json(self.client, "/api/verify", {"frames": FRAMES}).json()
        self.assertEqual(data["reason"], "turn_needed")
        return data

    def watch(self, token, report):
        with mock.patch("attendance.views.face_client.turn", return_value=report):
            return post_json(self.client, "/api/turn", {"token": token, "frames": FRAMES})

    def test_a_refused_turn_hands_back_the_ask_and_writes_nothing(self):
        data = self.ask()
        watched = self.watch(data["token"], {"turn": False, "reason": "not_turned", "seen": 16})
        self.assertEqual(watched.status_code, 200)
        self.assertEqual(watched.json()["direction"], data["direction"])
        self.assertNotIn("token", watched.json())
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_a_watched_burst_writes_nothing_and_then_the_record_lands(self):
        data = self.ask()
        watched = self.watch(data["token"], {"turn": True, "seen": 14})
        self.assertTrue(watched.json()["turn"])
        self.assertEqual(AttendanceRecord.objects.count(), 0)
        recorded = post_json(self.client, "/api/punch",
                             {"token": watched.json()["token"], "kind": "check_in"})
        self.assertEqual(recorded.status_code, 200)
        self.assertEqual(recorded.json()["kind"], "check_in")
        self.assertEqual(AttendanceRecord.objects.count(), 1)

    def test_a_burst_with_no_face_says_the_camera_found_nobody(self):
        data = self.ask()
        watched = self.watch(data["token"], {
            "turn": False, "seen": 0, "frames": 16, "reason": "no_face"})
        self.assertIn("found a face in 0 of 16", watched.json()["note"])

    def test_a_frozen_burst_says_the_camera_saw_no_movement(self):
        data = self.ask()
        watched = self.watch(data["token"], {
            "turn": False, "reason": "frozen", "seen": 16, "frames": 16, "span": 0.0})
        self.assertEqual(watched.json()["reason"], "frozen")
        self.assertIn("no movement", watched.json()["note"])

    def test_a_turn_the_other_way_says_so(self):
        data = self.ask()
        watched = self.watch(data["token"], {
            "turn": False, "seen": 16, "frames": 16, "reason": "wrong_way",
            "best_turn": 0.1, "other_way": 0.8, "needed": 0.5})
        self.assertEqual(watched.json()["reason"], "wrong_way")
        self.assertIn("the other way", watched.json()["note"])

    def test_a_token_this_server_did_not_mint_is_refused(self):
        self.assertEqual(post_json(self.client, "/api/turn", {"token": "nope", "frames": FRAMES}).status_code, 400)
        self.assertEqual(post_json(self.client, "/api/punch", {"token": "nope", "kind": "check_in"}).status_code, 400)
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_a_token_signed_for_something_else_is_refused(self):
        from django.core import signing

        other = signing.dumps({"employee_id": self.employee.id, "score": 0.9}, salt="not-liveness")
        self.assertEqual(post_json(self.client, "/api/punch", {"token": other, "kind": "check_in"}).status_code, 400)
        self.assertEqual(AttendanceRecord.objects.count(), 0)

    def test_a_disabled_employee_cannot_be_recorded_from_a_pass(self):
        data = self.ask()
        passed = self.watch(data["token"], {"turn": True}).json()["token"]
        self.employee.active = False
        self.employee.save(update_fields=["active"])
        recorded = post_json(self.client, "/api/punch", {"token": passed, "kind": "check_in"})
        self.assertEqual(recorded.json()["reason"], "inactive")
        self.assertEqual(AttendanceRecord.objects.count(), 0)


class TurnPlumbingTests(SimpleTestCase):
    """The turn threshold is a setting, not a constant buried in the face-service."""

    def setUp(self):
        self.app = pathlib.Path(settings.BASE_DIR).parent

    def test_the_switch_is_passed_to_both_services_and_documented(self):
        compose = (self.app / "docker-compose.yml").read_text()
        self.assertEqual(compose.count("LIVENESS: ${LIVENESS:-off}"), 2)
        example = (self.app / ".env.example").read_text()
        self.assertIn("LIVENESS=off", example)
        self.assertIn("photo of a registered employee can check in", example)

    def test_the_threshold_is_passed_to_the_face_service(self):
        compose = (self.app / "docker-compose.yml").read_text()
        self.assertIn("TURN_THRESHOLD: ${TURN_THRESHOLD:-0.5}", compose)
        self.assertNotIn("LIVENESS_DELTA", compose)

    def test_the_threshold_is_documented_for_whoever_has_to_tune_it(self):
        example = (self.app / ".env.example").read_text()
        self.assertIn("TURN_THRESHOLD=0.5", example)
        self.assertIn("too strict", example)
        self.assertIn("too loose", example)
        self.assertNotIn("LIVENESS_DELTA", example)

    def test_the_face_service_reads_it_from_the_environment(self):
        source = (self.app / "face-service" / "liveness.py").read_text()
        self.assertIn('os.environ.get("TURN_THRESHOLD", "0.5")', source)

    def test_the_page_sends_the_spacing_it_measured(self):
        source = (self.app / "web" / "attendance" / "static" / "js" / "scanner.js").read_text()
        self.assertIn("const BURST_GAP_MS = 75;", source)
        self.assertIn("const BURST_FRAMES = 16;", source)
        self.assertIn("gap_ms: burst.gapMs", source)

    def test_the_employee_pages_show_words_not_measurements(self):
        static = self.app / "web" / "attendance" / "static" / "js"
        for name in ("me.js", "kiosk.js"):
            source = (static / name).read_text()
            self.assertNotIn("data.note", source, name)
            self.assertIn("Turn your head to your", source, name)

    def test_no_page_still_watches_for_a_blink(self):
        static = self.app / "web" / "attendance" / "static" / "js"
        for name in ("scanner.js", "kiosk.js", "me.js"):
            source = (static / name).read_text().lower()
            self.assertNotIn("blink", source, name)
        kiosk = (self.app / "web" / "attendance" / "templates" / "attendance" / "kiosk.html").read_text()
        self.assertNotIn("blink", kiosk.lower())


class MeScheduleLiveTests(TestCase):
    """What the admin saves is what the employee sees, without a reload or a new sign-in."""

    def setUp(self):
        self.owner = Client()
        login_owner(self.owner)
        self.employee, password = make_employee()
        self.client = Client()
        self.client.post("/login", {"username": self.employee.username, "password": password})
        self.today = timezone.localdate()

    def save_day(self, break_start, break_end, shift_start="09:00", shift_end="17:00"):
        rows = []
        for row in services.schedule_edit_rows():
            values = {
                "weekday": row["weekday"],
                "working_day": row["weekday"] < 5,
                "shift_start": shift_start,
                "shift_end": shift_end,
                "break_start": "",
                "break_end": "",
            }
            if row["weekday"] == self.today.weekday():
                values.update(working_day=True, break_start=break_start, break_end=break_end)
            rows.append(values)
        return post_json(self.owner, "/api/schedule", {"rows": rows})

    def test_the_break_window_on_the_employee_page_is_exactly_what_was_saved(self):
        """No swap and no rounding on the way from the schedule row to the header."""
        self.assertEqual(self.save_day("13:05", "13:35").status_code, 200)
        page = self.client.get("/me")
        self.assertContains(page, "13:05 - 13:35")
        self.assertContains(page, "09:00 - 17:00")

    def test_a_saved_change_reaches_the_employee_without_a_new_sign_in(self):
        self.save_day("13:00", "13:30")
        first = self.client.get("/api/me/today").json()
        self.assertEqual(first["break_window"], "13:00 - 13:30")
        self.save_day("11:15", "11:45", shift_start="08:30", shift_end="16:30")
        second = self.client.get("/api/me/today").json()
        self.assertEqual(second["break_window"], "11:15 - 11:45")
        self.assertEqual(second["shift"], "08:30 - 16:30")

    def test_a_rest_day_shows_as_a_rest_day(self):
        rows = []
        for row in services.schedule_edit_rows():
            rows.append({
                "weekday": row["weekday"],
                "working_day": row["weekday"] != self.today.weekday(),
                "shift_start": "09:00",
                "shift_end": "17:00",
                "break_start": "",
                "break_end": "",
            })
        post_json(self.owner, "/api/schedule", {"rows": rows})
        self.assertEqual(self.client.get("/api/me/today").json()["shift"], "Rest day")

    def test_the_employee_api_needs_an_employee_session(self):
        self.assertEqual(Client().get("/api/me/today").status_code, 401)


class DefaultScheduleTests(TestCase):
    """A fresh install comes up with a real week, not an empty one."""

    def test_every_day_nobody_configured_gets_a_nine_to_five_with_a_lunch_hour(self):
        rows = list(Schedule.objects.order_by("weekday"))
        self.assertEqual(len(rows), 7)
        for row in rows:
            self.assertEqual((row.shift_start, row.shift_end), (dt.time(9, 0), dt.time(17, 0)))
            self.assertEqual((row.break_start, row.break_end), (dt.time(13, 0), dt.time(14, 0)))
        self.assertNotIn("2", {str(row.break_end) for row in rows})

    def test_the_fallback_without_rows_is_the_same_week(self):
        Schedule.objects.all().delete()
        payload = services.schedule_payload(timezone.localdate())
        self.assertEqual((payload["shift_start"], payload["shift_end"]), (dt.time(9, 0), dt.time(17, 0)))
        self.assertEqual((payload["break_start"], payload["break_end"]), (dt.time(13, 0), dt.time(14, 0)))
        self.assertEqual(services.break_label(payload), "13:00 - 14:00")


class VerifyBurstTests(TestCase):
    """The whole burst goes to the face-service, so one blurred frame cannot decide it."""

    def setUp(self):
        self.client = Client()
        self.today = timezone.localdate()
        freeze_clock(self, at(self.today, 9, 0))
        set_schedule(self.today.weekday(), "08:00", "18:00", "13:00", "14:00", grace=0)
        self.employee, _ = make_employee()

    def test_every_frame_of_the_burst_is_sent_for_matching(self):
        frames = ["one", "two", "three", "four"]
        with mock.patch("attendance.views.face_client.verify",
                        return_value={"match": False, "reason": "no_match", "score": 0.2}) as verify:
            post_json(self.client, "/api/verify", {"frames": frames})
        self.assertEqual(verify.call_args[0][0], frames)



class FacePhotoTests(TestCase):
    """The stored face: enrolment keeps it, the owner can look at it and replace it."""

    def setUp(self):
        self.client = Client()
        login_owner(self.client)
        self.employee, self.password = make_employee("Sara Hassan")

    def photo_url(self, employee=None):
        return "/api/employees/%d/photo" % (employee or self.employee).id

    def enroll_url(self, employee=None):
        return "/api/employees/%d/enroll" % (employee or self.employee).id

    @mock.patch("attendance.views.face_client.enroll")
    def test_enrolment_keeps_the_face_the_service_returned(self, enroll):
        enroll.return_value = {"ok": True, "crop_b64": "Q1JPUA=="}
        response = post_json(self.client, "/api/enroll", {"name": "Karim Mostafa", "image_b64": "AAAA"})
        self.assertEqual(response.status_code, 200)
        employee = Employee.objects.get(id=response.json()["employee_id"])
        self.assertEqual(employee.photo, "data:image/jpeg;base64,Q1JPUA==")

    @mock.patch("attendance.views.face_client.enroll")
    def test_a_blurred_photo_is_refused_with_a_plain_reason(self, enroll):
        enroll.side_effect = face_client.FaceServiceError("blurry", status=422)
        response = post_json(self.client, "/api/enroll", {"name": "Karim Mostafa", "image_b64": "AAAA"})
        self.assertEqual(response.status_code, 422)
        self.assertIn("blurred", response.json()["message"])
        self.assertEqual(Employee.objects.count(), 1)

    def test_the_stored_face_is_served_to_the_owner(self):
        Employee.objects.filter(id=self.employee.id).update(
            photo="data:image/jpeg;base64," + base64.b64encode(b"jpegbytes").decode())
        response = self.client.get(self.photo_url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertEqual(response.content, b"jpegbytes")

    def test_the_stored_face_is_not_public(self):
        Employee.objects.filter(id=self.employee.id).update(photo="data:image/jpeg;base64,QUJD")
        self.assertEqual(Client().get(self.photo_url()).status_code, 401)
        employee_client = Client()
        employee_client.post("/login", {"username": self.employee.username, "password": self.password})
        self.assertEqual(employee_client.get(self.photo_url()).status_code, 401)

    def test_an_employee_without_a_photo_has_nothing_to_show(self):
        self.assertEqual(self.client.get(self.photo_url()).status_code, 404)

    @mock.patch("attendance.views.face_client.enroll")
    def test_a_new_photo_replaces_the_old_one_and_keeps_the_person(self, enroll):
        enroll.return_value = {"ok": True, "crop_b64": "TkVX"}
        Employee.objects.filter(id=self.employee.id).update(photo="data:image/jpeg;base64,T0xE")
        response = post_json(self.client, self.enroll_url(), {"image_b64": "AAAA"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["photo_url"], self.photo_url())
        self.assertEqual(Employee.objects.get(id=self.employee.id).photo, "data:image/jpeg;base64,TkVX")
        enroll.assert_called_once_with(self.employee.id, "Sara Hassan", "AAAA")

    @mock.patch("attendance.views.face_client.enroll")
    def test_a_refused_photo_leaves_the_old_one_in_place(self, enroll):
        enroll.side_effect = face_client.FaceServiceError("many_faces", status=422)
        Employee.objects.filter(id=self.employee.id).update(photo="data:image/jpeg;base64,T0xE")
        response = post_json(self.client, self.enroll_url(), {"image_b64": "AAAA"})
        self.assertEqual(response.status_code, 422)
        self.assertIn("More than one person", response.json()["message"])
        self.assertEqual(Employee.objects.get(id=self.employee.id).photo, "data:image/jpeg;base64,T0xE")

    @mock.patch("attendance.views.face_client.enroll")
    def test_a_face_service_that_is_down_says_so_and_changes_nothing(self, enroll):
        enroll.side_effect = face_client.FaceServiceError("unreachable")
        Employee.objects.filter(id=self.employee.id).update(photo="data:image/jpeg;base64,T0xE")
        response = post_json(self.client, self.enroll_url(), {"image_b64": "AAAA"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(Employee.objects.get(id=self.employee.id).photo, "data:image/jpeg;base64,T0xE")

    def test_only_the_owner_can_replace_a_photo(self):
        self.assertEqual(post_json(Client(), self.enroll_url(), {"image_b64": "AAAA"}).status_code, 401)

    def test_an_unknown_employee_is_not_found(self):
        self.assertEqual(post_json(self.client, "/api/employees/9999/enroll",
                                   {"image_b64": "AAAA"}).status_code, 404)

    def test_the_employees_list_shows_who_has_a_stored_face(self):
        Employee.objects.filter(id=self.employee.id).update(photo="data:image/jpeg;base64,QUJD")
        page = self.client.get("/admin").content.decode()
        self.assertIn('class="avatar-img"', page)
        self.assertIn(self.photo_url(), page)


# ---------- the week ----------

def punch(employee, day, hour, minute, kind="check_in", late=0):
    """One scan on a day, at the hour the test chose."""
    return AttendanceRecord.objects.create(employee=employee, kind=kind,
                                           recorded_at=at(day, hour, minute), score=0.9,
                                           late_minutes=late)


def backdate(employee, day):
    """The account existed before the week, so no day reads "Not yet started"."""
    Employee.objects.filter(id=employee.id).update(created_at=at(day, 8, 0))
    employee.refresh_from_db()
    return employee


class WeekSummaryTests(TestCase):
    """The employee's week: seven days, the month table's words, one badge a day."""

    def setUp(self):
        self.today = dt.date(2026, 12, 10)          # a Thursday
        freeze_clock(self, at(self.today, 10, 0))
        for weekday in range(7):
            set_schedule(weekday, "09:00", "17:00")
        self.sara, _ = make_employee("Sara Hassan")
        backdate(self.sara, dt.date(2026, 12, 1))

    def test_the_week_is_seven_days_starting_on_monday(self):
        summary = services.week_summary(self.sara)
        self.assertEqual(len(summary["days"]), 7)
        self.assertEqual(dt.date.fromisoformat(summary["week_start"]).weekday(), 0)
        self.assertEqual(summary["week_start"], "2026-12-07")
        self.assertEqual(summary["week_end"], "2026-12-13")
        self.assertEqual([d["dow"] for d in summary["days"]],
                         ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])
        self.assertEqual([d["day_number"] for d in summary["days"]],
                         [7, 8, 9, 10, 11, 12, 13])

    def test_a_non_working_weekday_is_a_rest_day(self):
        set_schedule(4, "09:00", "17:00", working_day=False)
        row = services.week_summary(self.sara)["days"][4]     # Friday
        self.assertTrue(row["is_rest"])
        self.assertEqual(row["shift"], "Rest day")
        self.assertEqual(row["status"], "Rest day")

    def test_a_day_still_ahead_is_not_yet_not_absent(self):
        row = services.week_summary(self.sara)["days"][6]     # Sunday 13
        self.assertTrue(row["is_future"])
        self.assertEqual(row["status"], "Not yet")

    def test_an_approved_leave_reads_on_leave_with_its_note(self):
        LeaveRequest.objects.create(employee=self.sara, day=dt.date(2026, 12, 14),
                                    status=LeaveRequest.APPROVED, note="Dentist")
        row = services.week_summary(self.sara, anchor=dt.date(2026, 12, 14))["days"][0]
        self.assertEqual(row["status"], "On leave")
        self.assertEqual(row["leave"], LeaveRequest.APPROVED)
        self.assertEqual(row["leave_label"], "Dentist \u00b7 approved")

    def test_a_waiting_request_reads_leave_requested(self):
        LeaveRequest.objects.create(employee=self.sara, day=dt.date(2026, 12, 14),
                                    status=LeaveRequest.PENDING, note="Family")
        row = services.week_summary(self.sara, anchor=dt.date(2026, 12, 14))["days"][0]
        self.assertEqual(row["status"], "Leave requested")
        self.assertEqual(row["leave"], LeaveRequest.PENDING)
        self.assertEqual(row["badge"], "pending")
        self.assertEqual(row["leave_label"], "Family \u00b7 waiting for approval")

    def test_a_withdrawn_request_leaves_the_day_as_it_was(self):
        day = dt.date(2026, 12, 14)
        plain = services.week_summary(self.sara, anchor=day)["days"][0]
        LeaveRequest.objects.create(employee=self.sara, day=day,
                                    status=LeaveRequest.WITHDRAWN, note="Changed my mind")
        after = services.week_summary(self.sara, anchor=day)["days"][0]
        self.assertEqual(after["status"], plain["status"])
        self.assertIsNone(after["leave"])
        self.assertEqual(after["leave_label"], "")

    def test_the_forward_arrow_stops_at_the_last_week_something_is_booked_in(self):
        self.assertFalse(services.week_summary(self.sara)["can_go_forward"])
        LeaveRequest.objects.create(employee=self.sara, day=dt.date(2026, 12, 28),
                                    status=LeaveRequest.PENDING, note="Travel")
        self.assertTrue(services.week_summary(self.sara)["can_go_forward"])
        booked = services.week_summary(self.sara, anchor=dt.date(2026, 12, 28))
        self.assertFalse(booked["can_go_forward"])
        # A week past the limit is clamped to the furthest week there is to see.
        past = services.week_summary(self.sara, anchor=dt.date(2027, 2, 1))
        self.assertEqual(past["week_start"], "2026-12-28")

    def test_the_back_arrow_stops_at_the_week_of_the_first_record(self):
        punch(self.sara, dt.date(2026, 12, 2), 9, 0)          # the week before this one
        self.assertTrue(services.week_summary(self.sara)["can_go_back"])
        first_week = services.week_summary(self.sara, anchor=dt.date(2026, 12, 2))
        self.assertFalse(first_week["can_go_back"])           # nothing before it

    def test_the_totals_add_up_the_way_the_card_says(self):
        punch(self.sara, dt.date(2026, 12, 7), 9, 0)
        punch(self.sara, dt.date(2026, 12, 7), 12, 0, "break_start")
        punch(self.sara, dt.date(2026, 12, 7), 13, 0, "break_end")
        punch(self.sara, dt.date(2026, 12, 7), 17, 0, "check_out")
        punch(self.sara, dt.date(2026, 12, 10), 9, 10, late=10)   # today, late, still open
        LeaveRequest.objects.create(employee=self.sara, day=dt.date(2026, 12, 8),
                                    status=LeaveRequest.APPROVED, note="Dentist")
        set_schedule(4, "09:00", "17:00", working_day=False)
        totals = services.week_summary(self.sara)["totals"]
        self.assertEqual(totals["worked"], 2)                 # Mon and Thu
        self.assertEqual(totals["late"], 1)                   # Thu
        self.assertEqual(totals["absent"], 1)                 # Wed, over and nothing happened
        self.assertEqual(totals["leave"], 1)                  # Tue
        self.assertEqual(totals["rest"], 1)                   # Fri
        self.assertEqual(totals["net"], services._duration(7 * 3600 + 50 * 60))

    def test_the_picked_day_marks_one_row_and_only_inside_the_week(self):
        summary = services.week_summary(self.sara, picked_day=dt.date(2026, 12, 9))
        picked = [d for d in summary["days"] if d["is_picked"]]
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0]["date"], "2026-12-09")
        self.assertEqual(summary["picked_iso"], "2026-12-09")
        outside = services.week_summary(self.sara, picked_day=dt.date(2026, 12, 20))
        self.assertEqual([d for d in outside["days"] if d["is_picked"]], [])
        self.assertEqual(outside["picked_iso"], "")


class OwnerWeekTests(TestCase):
    """The same week for everybody: people down, days across."""

    def setUp(self):
        self.today = dt.date(2026, 12, 10)
        freeze_clock(self, at(self.today, 10, 0))
        for weekday in range(7):
            set_schedule(weekday, "09:00", "17:00")
        self.sara, _ = make_employee("Sara Hassan")
        self.omar, _ = make_employee("Omar Adel")
        backdate(self.sara, dt.date(2026, 12, 1))
        backdate(self.omar, dt.date(2026, 12, 1))

    def test_every_person_gets_seven_cells_in_week_order(self):
        punch(self.sara, dt.date(2026, 12, 9), 9, 0)
        punch(self.sara, dt.date(2026, 12, 9), 17, 0, "check_out")
        week = services.owner_week_summary()
        self.assertEqual(len(week["days"]), 7)
        self.assertEqual(week["week_start"], "2026-12-07")
        for person in week["people"]:
            self.assertEqual(len(person["cells"]), 7)
            self.assertEqual([c["iso"] for c in person["cells"]],
                             [d["iso"] for d in week["days"]])
        sara = [p for p in week["people"] if p["name"] == "Sara Hassan"][0]
        self.assertEqual(sara["week_net"], services._duration(sara["week_net_seconds"]))
        self.assertEqual(sara["week_net_seconds"], 8 * 3600)
        self.assertEqual(sara["cells"][2]["status"], "Out")
        self.assertEqual(week["days"][2]["present"], 1)       # Wed: only Sara
        self.assertEqual(week["days"][2]["net"], "8h 00m")

    def test_a_rest_day_is_rest_for_everyone_and_never_absent(self):
        set_schedule(4, "09:00", "17:00", working_day=False)
        week = services.owner_week_summary()
        self.assertTrue(week["days"][4]["is_rest"])
        for person in week["people"]:
            self.assertEqual(person["cells"][4]["status"], "Rest")
            self.assertEqual(person["cells"][4]["kind"], "muted")
            self.assertNotEqual(person["cells"][4]["status"], "Absent")

    def test_a_day_still_ahead_is_empty_and_never_absent(self):
        week = services.owner_week_summary()
        for person in week["people"]:
            self.assertEqual(person["cells"][6]["status"], "")     # Sunday 13
            self.assertIsNone(person["cells"][6]["kind"])
        self.assertEqual(week["days"][6]["absent"], 0)

    def test_a_disabled_person_shows_only_if_they_have_a_record(self):
        nour, _ = make_employee("Nour Adel", active=False)
        backdate(nour, dt.date(2026, 12, 1))
        week = services.owner_week_summary()
        self.assertNotIn("Nour Adel", [p["name"] for p in week["people"]])
        punch(nour, dt.date(2026, 12, 8), 9, 0)
        week = services.owner_week_summary()
        self.assertIn("Nour Adel", [p["name"] for p in week["people"]])

    def test_a_late_day_and_an_absent_day_are_counted_per_person(self):
        punch(self.sara, dt.date(2026, 12, 9), 9, 40, late=40)
        week = services.owner_week_summary()
        sara = [p for p in week["people"] if p["name"] == "Sara Hassan"][0]
        self.assertEqual(sara["cells"][2]["status"], "Late 40m")
        self.assertEqual(sara["late_days"], 1)
        # Monday, Tuesday and today are past their check-in with nothing recorded.
        self.assertEqual(sara["absent_days"], 3)


class WeekPageTests(TestCase):
    """Both pages, rendered: the week card and the grid, and the day view still day."""

    def setUp(self):
        self.today = dt.date(2026, 12, 10)
        freeze_clock(self, at(self.today, 10, 0))
        for weekday in range(7):
            set_schedule(weekday, "09:00", "17:00")
        self.sara, password = make_employee("Sara Hassan")
        backdate(self.sara, dt.date(2026, 12, 1))
        self.employee = Client()
        self.employee.post("/login", {"username": self.sara.username, "password": password})
        self.owner = Client()
        login_owner(self.owner)

    def test_the_employee_page_shows_the_week(self):
        page = self.employee.get("/me/week?week=2026-12-07")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Your week")
        self.assertContains(page, 'class="week"')
        self.assertNotContains(page, "Show day")
        self.assertNotContains(page, "month-pill")

    def test_a_day_in_the_link_opens_its_week_and_marks_the_day(self):
        # Forward reaches the week a request is waiting in, so 16 December is reachable.
        LeaveRequest.objects.create(employee=self.sara, day=dt.date(2026, 12, 21),
                                    status=LeaveRequest.PENDING, note="Family")
        page = self.employee.get("/me/week?day=2026-12-16")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "You jumped here")
        self.assertContains(page, "14 - 20 Dec")

    def test_the_owner_week_renders_the_grid_and_no_day_table(self):
        page = self.owner.get("/admin?view=week")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Log for the week")
        self.assertContains(page, 'class="wgrid"')
        self.assertNotContains(page, 'id="log-body"')
        self.assertNotContains(page, 'id="date"')
        self.assertNotContains(page, 'id="stats"')

    def test_the_owner_day_view_is_still_the_day_view(self):
        page = self.owner.get("/admin")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Log for the day")
        self.assertContains(page, 'id="log-body"')
        self.assertContains(page, 'id="date"')
        self.assertNotContains(page, 'class="wgrid"')

    def test_the_switch_points_at_this_week_and_at_the_day_it_opens(self):
        day_page = self.owner.get("/admin")
        self.assertContains(day_page, "/admin?view=week&week=2026-12-10")
        week_page = self.owner.get("/admin?view=week&week=2026-12-07")
        self.assertContains(week_page, "/admin?date=2026-12-07")


class LogoLinkTests(TestCase):
    """The FaceGate logo goes home. It never lands on a page that starts a camera."""

    def test_the_owner_sidebar_logo_goes_to_the_dashboard(self):
        login_owner(self.client)
        for path in ("/admin", "/schedule", "/admin/archive"):
            page = self.client.get(path).content.decode()
            self.assertIn('<a class="brand" href="/admin">', page, path)
            self.assertNotIn('class="brand" href="/kiosk"', page, path)

    def test_the_employee_sidebar_logo_goes_to_the_employee_page(self):
        employee, password = make_employee("Sara Hassan")
        self.client.post("/login", {"username": employee.username, "password": password})
        page = self.client.get("/me").content.decode()
        self.assertIn('<a class="brand" href="/me">', page)
        self.assertNotIn('class="brand" href="/kiosk"', page)

    def test_the_add_employee_header_logo_does_not_open_the_kiosk(self):
        login_owner(self.client)
        page = self.client.get("/enroll").content.decode()
        self.assertIn('<a class="brand" href="/admin">', page)
        self.assertNotIn('href="/kiosk"><span class="mark">', page)


class AddEmployeePhotoTests(TestCase):
    """The add-employee screen takes a photo from a file, not from the owner's camera."""

    def setUp(self):
        login_owner(self.client)

    def test_the_page_offers_a_photo_file_and_no_camera_on_load(self):
        page = self.client.get("/enroll")
        self.assertEqual(page.status_code, 200)
        # One button opens the picker; the input itself is hidden, so a stray click on
        # the field around it cannot open the dialog.
        self.assertContains(page, 'id="pick"')
        self.assertContains(page, 'id="file" type="file" accept="image/*" hidden')
        self.assertContains(page, 'id="save"')
        # The camera is there only when he asks for it, so opening the page never turns
        # his own camera on.
        self.assertContains(page, 'id="camera-frame" hidden')
        self.assertContains(page, 'id="camera-actions" hidden')
        self.assertContains(page, "Use this computer's camera instead")

    def test_a_chosen_photo_can_be_removed_or_replaced_before_saving(self):
        page = self.client.get("/enroll").content.decode()
        # The chosen photo sits in its own block with one way to take it away again.
        self.assertIn('id="preview-wrap" hidden', page)
        self.assertIn('id="pick-remove"', page)
        # And the picker is the same single button after a choice, so choosing again
        # replaces what was chosen.
        self.assertIn('id="pick-label"', page)
        self.assertNotIn('<input id="file" type="file" accept="image/*">', page)

    @mock.patch("attendance.views.face_client.enroll")
    def test_an_uploaded_photo_is_stored_the_way_the_avatar_panel_stores_one(self, enroll):
        enroll.return_value = {"ok": True, "crop_b64": "CROP"}
        response = post_json(self.client, "/api/enroll",
                             {"name": "Sara Hassan", "image_b64": "AAAA"})
        self.assertEqual(response.status_code, 200)
        employee = Employee.objects.get(name="Sara Hassan")
        # The face the service kept is what the row carries, exactly as a re-enrol does.
        self.assertEqual(employee.photo, "data:image/jpeg;base64,CROP")
        self.assertTrue(employee.active)
        enroll.assert_called_once()
        self.assertEqual(enroll.call_args[0][0], employee.id)

    @mock.patch("attendance.views.face_client.enroll")
    def test_a_refused_photo_creates_nobody_and_says_why(self, enroll):
        enroll.side_effect = face_client.FaceServiceError("blurry", status=422)
        response = post_json(self.client, "/api/enroll",
                             {"name": "Sara Hassan", "image_b64": "AAAA"})
        self.assertEqual(response.status_code, 422)
        self.assertIn("blurred", response.json()["message"])
        # Nothing half-made: no account, so the name can be added again straight away.
        self.assertEqual(Employee.objects.count(), 0)

    @mock.patch("attendance.views.face_client.enroll")
    def test_each_refusal_reason_has_plain_words(self, enroll):
        cases = {
            "no_face": "No face found",
            "too_small": "too small",
            "many_faces": "More than one person",
            "blurry": "blurred",
        }
        for reason, words in cases.items():
            enroll.side_effect = face_client.FaceServiceError(reason, status=422)
            response = post_json(self.client, "/api/enroll",
                                 {"name": "Sara Hassan", "image_b64": "AAAA"})
            self.assertEqual(response.status_code, 422)
            self.assertIn(words, response.json()["message"])
            self.assertEqual(Employee.objects.count(), 0)


class RemovePhotoTests(TestCase):
    """His face can sit on more than one row; the wrong one must be clearable."""

    def setUp(self):
        login_owner(self.client)
        self.employee, _ = make_employee("Sara Hassan")
        Employee.objects.filter(id=self.employee.id).update(
            photo="data:image/jpeg;base64,QUJD", embedding=b"\x00\x01\x02")

    def test_removing_the_photo_clears_the_face_and_the_embedding(self):
        response = post_json(self.client, f"/api/employees/{self.employee.id}/photo/remove", {})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["has_photo"])
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.photo, "")
        self.assertIsNone(self.employee.embedding)

    def test_a_removed_face_cannot_be_matched(self):
        """Matching reads the embedding, so clearing it is what stops the match."""
        post_json(self.client, f"/api/employees/{self.employee.id}/photo/remove", {})
        self.employee.refresh_from_db()
        rows = Employee.objects.filter(active=True, embedding__isnull=False).values_list("id", flat=True)
        self.assertNotIn(self.employee.id, list(rows))

    def test_the_row_says_when_there_is_no_stored_face(self):
        page = self.client.get("/admin").content.decode()
        self.assertNotIn("No face", page)
        post_json(self.client, f"/api/employees/{self.employee.id}/photo/remove", {})
        page = self.client.get("/admin").content.decode()
        self.assertIn("No face", page)
        self.assertNotIn(f'data-remove-photo="{self.employee.id}"', page)

    def test_the_photo_still_works_after_the_face_was_taken_away(self):
        post_json(self.client, f"/api/employees/{self.employee.id}/photo/remove", {})
        with mock.patch("attendance.views.face_client.enroll") as enroll:
            enroll.return_value = {"ok": True, "crop_b64": "CROP"}
            response = post_json(self.client, f"/api/employees/{self.employee.id}/enroll",
                                 {"image_b64": "AAAA"})
        self.assertEqual(response.status_code, 200)
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.photo, "data:image/jpeg;base64,CROP")

    def test_an_unknown_employee_is_refused(self):
        response = post_json(self.client, "/api/employees/9999/photo/remove", {})
        self.assertEqual(response.status_code, 404)

    def test_removing_needs_the_owner(self):
        response = post_json(Client(), f"/api/employees/{self.employee.id}/photo/remove", {})
        self.assertEqual(response.status_code, 401)


class EarlyLeaveTests(TestCase):
    """Leaving early: the person asks, the owner answers, and the check-out stays quiet.

    Shift 09:00-17:00. Nothing in this flow writes a punch: the person still checks out at
    the kiosk, and an approved request only decides whether the check-out is asked about.
    """

    def setUp(self):
        self.today = timezone.localdate()
        self.employee, password = make_employee()
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00", grace=5)
        self.client = Client()
        self.client.post("/login", {"username": self.employee.username, "password": password})
        self.owner = Client()
        login_owner(self.owner)

    def check_in(self, hour=9, minute=0):
        now = at(self.today, hour, minute)
        with mock.patch("attendance.services.timezone.now", return_value=now):
            record, status, _ = services.record_punch(
                self.employee.id, AttendanceRecord.CHECK_IN, 0.9)
        self.assertIsNone(status)
        return record

    def test_asking_to_leave_early_writes_no_punch_and_waits_for_the_owner(self):
        self.check_in()
        response = post_json(self.client, "/api/me/early-leave",
                             {"leave_at": "15:30", "reason": "doctor", "note": "clinic"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(AttendanceRecord.objects.count(), 1)
        fix = FixRequest.objects.get()
        self.assertEqual(fix.kind, FixRequest.EARLY_LEAVE)
        self.assertEqual(fix.status, FixRequest.PENDING)
        self.assertEqual(fix.leave_at, dt.time(15, 30))
        self.assertIsNone(fix.punch)
        self.assertIn("Waiting for the owner", body["guide"]["banner"]["text"])
        self.assertEqual(body["guide"]["banner"]["kind"], "muted")

    def test_the_time_is_twenty_four_hour_and_a_bad_time_is_refused(self):
        self.check_in()
        bad = post_json(self.client, "/api/me/early-leave",
                        {"leave_at": "3:30 PM", "reason": "doctor"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("HH:MM", bad.json()["message"])
        self.assertFalse(FixRequest.objects.exists())
        good = post_json(self.client, "/api/me/early-leave",
                         {"leave_at": "15:30", "reason": "family"})
        self.assertTrue(good.json()["ok"])
        self.assertEqual(FixRequest.objects.get().leave_at, dt.time(15, 30))

    def test_only_one_request_a_day(self):
        self.check_in()
        post_json(self.client, "/api/me/early-leave", {"leave_at": "15:30", "reason": "doctor"})
        again = post_json(self.client, "/api/me/early-leave", {"leave_at": "16:00", "reason": "doctor"})
        self.assertEqual(again.status_code, 400)
        self.assertEqual(FixRequest.objects.count(), 1)

    def test_the_owner_approves_and_the_punches_are_untouched(self):
        self.check_in()
        post_json(self.client, "/api/me/early-leave", {"leave_at": "15:30", "reason": "doctor"})
        fix = FixRequest.objects.get()
        answer = post_json(self.owner, f"/api/fix/{fix.id}/decide", {"approve": True})
        self.assertTrue(answer.json()["ok"])
        fix.refresh_from_db()
        self.assertEqual(fix.status, FixRequest.APPROVED)
        self.assertEqual(fix.decided_by, "admin")
        # The day is still one check-in: the yes is permission, not a record.
        self.assertEqual(AttendanceRecord.objects.count(), 1)
        self.assertFalse(AttendanceRecord.objects.filter(voided=True).exists())
        page = self.client.get("/me")
        self.assertContains(page, "Leaving at 15:30 was approved")

    def test_the_owner_rejects_and_the_page_says_nothing_about_a_yes(self):
        self.check_in()
        post_json(self.client, "/api/me/early-leave", {"leave_at": "15:30", "reason": "personal"})
        fix = FixRequest.objects.get()
        answer = post_json(self.owner, f"/api/fix/{fix.id}/decide", {"approve": False})
        self.assertTrue(answer.json()["ok"])
        fix.refresh_from_db()
        self.assertEqual(fix.status, FixRequest.REJECTED)
        page = self.client.get("/me")
        self.assertNotContains(page, "was approved")

    def test_a_check_out_more_than_thirty_minutes_early_asks_first(self):
        self.check_in()
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 15, 0)):
            record, status, extra = services.record_punch(
                self.employee.id, AttendanceRecord.CHECK_OUT, 0.9)
        self.assertIsNone(record)
        self.assertEqual(status, "confirm")
        self.assertIn("Leave early?", extra["guard"]["title"])
        self.assertIn("2h 00m", extra["guard"]["body"])
        self.assertEqual(AttendanceRecord.objects.count(), 1)
        # Saying yes records it, once.
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 15, 0)):
            record, status, _ = services.record_punch(
                self.employee.id, AttendanceRecord.CHECK_OUT, 0.9, confirm=True)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.CHECK_OUT)

    def test_an_approved_request_lets_the_same_check_out_pass_without_a_question(self):
        self.check_in()
        post_json(self.client, "/api/me/early-leave", {"leave_at": "15:00", "reason": "doctor"})
        fix = FixRequest.objects.get()
        post_json(self.owner, f"/api/fix/{fix.id}/decide", {"approve": True})
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 15, 0)):
            record, status, _ = services.record_punch(
                self.employee.id, AttendanceRecord.CHECK_OUT, 0.9)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.CHECK_OUT)

    def test_checking_out_less_than_thirty_minutes_early_never_asks(self):
        self.check_in()
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 16, 40)):
            record, status, _ = services.record_punch(
                self.employee.id, AttendanceRecord.CHECK_OUT, 0.9)
        self.assertIsNone(status)
        self.assertEqual(record.kind, AttendanceRecord.CHECK_OUT)

    def test_the_day_is_marked_left_early_with_the_minutes(self):
        self.check_in()
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 15, 0)):
            services.record_punch(self.employee.id, AttendanceRecord.CHECK_OUT, 0.9, confirm=True)
        detail = services.day_detail(self.employee, self.today)
        self.assertEqual(detail["left_early_minutes"], 120)
        self.assertEqual(detail["left_early"], "2h 00m")
        guide = services.day_guide(self.employee)
        self.assertEqual(guide["left_early_minutes"], 120)
        self.assertEqual(guide["line"], "You checked out 2h 00m early")
        # The owner's log of the day carries the same mark.
        rows = [r for r in services.day_summary(self.today)["per_employee"] if r["employee_id"] == self.employee.id]
        self.assertEqual(rows[0]["left_early"], "2h 00m")
        self.assertEqual(rows[0]["left_early_minutes"], 120)

    def test_a_check_out_on_time_is_not_marked_early(self):
        self.check_in()
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 17, 2)):
            services.record_punch(self.employee.id, AttendanceRecord.CHECK_OUT, 0.9)
        detail = services.day_detail(self.employee, self.today)
        self.assertEqual(detail["left_early_minutes"], 0)
        self.assertEqual(services.day_guide(self.employee)["line"], "You checked out on time")


class CalmPageTests(TestCase):
    """The one card, and the rules it keeps."""

    def setUp(self):
        self.today = timezone.localdate()
        self.employee, password = make_employee()
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00", grace=5)
        self.client = Client()
        self.client.post("/login", {"username": self.employee.username, "password": password})

    def punch(self, kind, hour, minute):
        now = at(self.today, hour, minute)
        with mock.patch("attendance.services.timezone.now", return_value=now):
            record, status, _ = services.record_punch(self.employee.id, kind, 0.9, confirm=True)
        return record

    def test_the_first_state_offers_one_button_and_one_sentence(self):
        freeze_clock(self, at(self.today, 8, 52))
        guide = services.day_guide(self.employee)
        self.assertEqual(guide["state"], "idle")
        self.assertEqual(guide["primary"]["kind"], AttendanceRecord.CHECK_IN)
        self.assertEqual(guide["say"], "You have not checked in yet.")
        self.assertEqual(guide["big"]["value"], "08:52")
        page = self.client.get("/me")
        self.assertContains(page, 'id="calm-primary"')
        self.assertContains(page, "08:52")

    def test_no_reminder_and_no_countdown_writes_anything(self):
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        # A break window opening in five minutes is a banner, not a record.
        freeze_clock(self, at(self.today, 12, 56))
        guide = services.day_guide(self.employee)
        self.assertEqual(guide["reminder"]["kind"], "break_soon")
        self.assertEqual(guide["reminder"]["text"], "Your break window opens in 5 minutes")
        self.assertEqual(guide["primary"]["kind"], AttendanceRecord.BREAK_START)
        self.assertEqual(AttendanceRecord.objects.count(), 1)

    def test_the_break_countdown_starts_on_the_tap(self):
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        freeze_clock(self, at(self.today, 13, 10))
        self.assertIsNone(services.day_guide(self.employee)["countdown"])
        self.punch(AttendanceRecord.BREAK_START, 13, 10)
        freeze_clock(self, at(self.today, 13, 12))
        countdown = services.day_guide(self.employee)["countdown"]
        self.assertEqual(countdown["total_seconds"], 60 * 60)
        self.assertEqual(countdown["seconds_left"], 58 * 60)
        self.assertEqual(countdown["ends_at"], "14:10")

    def test_the_last_five_minutes_say_the_break_is_ending(self):
        # Five minutes left is not "over": the sentence, the countdown and the button agree.
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        self.punch(AttendanceRecord.BREAK_START, 13, 10)
        freeze_clock(self, at(self.today, 14, 7))
        guide = services.day_guide(self.employee)
        self.assertEqual(guide["reminder"]["text"], "Your break ends in 3 minutes.")
        self.assertEqual(guide["primary"]["kind"], AttendanceRecord.BREAK_END)
        self.assertEqual(guide["say"],
                         "You are on break until 14:10. Take the full break if you need it.")
        self.assertEqual(guide["countdown"]["seconds_left"], 180)

    def test_after_the_break_ends_the_card_says_so_and_still_offers_end_break(self):
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        self.punch(AttendanceRecord.BREAK_START, 13, 10)
        freeze_clock(self, at(self.today, 14, 15))
        guide = services.day_guide(self.employee)
        self.assertEqual(guide["reminder"]["text"], "Your break is over. End it when you are back.")
        self.assertEqual(guide["primary"]["kind"], AttendanceRecord.BREAK_END)
        self.assertEqual(guide["say"], "Your break ended at 14:10.")
        self.assertEqual(guide["big"]["label"], "your 60-minute break is finished")
        self.assertEqual(guide["countdown"]["seconds_left"], 0)

    def test_the_punch_after_a_break_start_closes_the_break_at_its_own_time(self):
        # A break is never left open across a later punch: the check-in at 13:20 is the
        # break's end, so the day reads as the break it actually was.
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        self.punch(AttendanceRecord.BREAK_START, 13, 10)
        # The later check-in is written straight in: the punch rules refuse a second one,
        # and this is the shape a repaired day has (the same shape the owner sees).
        AttendanceRecord.objects.create(
            employee=self.employee, kind=AttendanceRecord.CHECK_IN,
            recorded_at=at(self.today, 13, 20), score=0.8,
        )
        freeze_clock(self, at(self.today, 14, 15))
        state = services.punch_state(self.employee)
        self.assertEqual(services._fmt(state["break_end"].recorded_at), "13:20")
        guide = services.day_guide(self.employee)
        self.assertNotIn("never ended", guide["say"])
        facts = {row["k"]: row["v"] for row in guide["facts"]}
        self.assertEqual(facts.get("Break"), "13:10 - 13:20")
        # 14:15 is the middle of the shift, so nothing is promoted: Check out is offered
        # beside the big button instead of being it.
        self.assertIsNone(guide["primary"])
        self.assertIn({"kind": AttendanceRecord.CHECK_OUT, "label": "Check out"},
                      guide["secondary"])

    def test_a_day_that_ends_on_a_break_start_says_the_break_was_never_ended(self):
        # The one shape with no end: the last punch is the break start and nothing follows.
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        self.punch(AttendanceRecord.BREAK_START, 13, 10)
        freeze_clock(self, at(self.today, 14, 15))
        guide = services.day_guide(self.employee)
        facts = {row["k"]: row["v"] for row in guide["facts"]}
        self.assertEqual(facts.get("Break"), "13:10 - not ended")
        self.assertEqual(guide["primary"]["kind"], AttendanceRecord.BREAK_END)

    def _break_of(self, minutes):
        """Check in at 9, take a break at 13:10 of that length, and come back."""
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        self.punch(AttendanceRecord.BREAK_START, 13, 10)
        back = at(self.today, 13, 10) + dt.timedelta(minutes=minutes)
        AttendanceRecord.objects.create(
            employee=self.employee, kind=AttendanceRecord.CHECK_IN,
            recorded_at=back, score=0.8,
        )

    def test_a_break_under_the_minimum_does_not_count_and_does_not_use_up_the_day(self):
        self._break_of(4)
        freeze_clock(self, at(self.today, 13, 30))
        state = services.punch_state(self.employee)
        self.assertFalse(state["break_taken"])
        guide = services.day_guide(self.employee)
        self.assertEqual(
            guide["say"],
            "Your break at 13:10 lasted 4 minutes, under the 5-minute minimum, so it does not count.",
        )
        facts = {row["k"]: row["v"] for row in guide["facts"]}
        self.assertNotIn("Break", facts)
        # The window still offers the break, and the four minutes count as work.
        self.assertEqual(guide["primary"]["kind"], AttendanceRecord.BREAK_START)
        recs = services.day_records(self.employee)
        day_facts = services._day_facts(recs, at(self.today, 13, 30), live=True)
        self.assertEqual(day_facts["net_seconds"], int(4.5 * 3600))

    def test_a_break_of_the_minimum_counts_and_is_taken_off_the_hours(self):
        self._break_of(5)
        freeze_clock(self, at(self.today, 13, 30))
        state = services.punch_state(self.employee)
        self.assertTrue(state["break_taken"])
        guide = services.day_guide(self.employee)
        self.assertNotIn("minimum", guide["say"])
        facts = {row["k"]: row["v"] for row in guide["facts"]}
        self.assertEqual(facts.get("Break"), "13:10 - 13:15")
        recs = services.day_records(self.employee)
        day_facts = services._day_facts(recs, at(self.today, 13, 30), live=True)
        self.assertEqual(day_facts["net_seconds"], int(4.5 * 3600) - 300)

    def test_a_used_break_leaves_the_window_open_for_another(self):
        # A day can hold more than one break, so the window is never spent: inside it the
        # card offers another break and says what the day has cost so far.
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        self.punch(AttendanceRecord.BREAK_START, 9, 30)
        self.punch(AttendanceRecord.BREAK_END, 9, 45)
        freeze_clock(self, at(self.today, 13, 10))
        guide = services.day_guide(self.employee)
        self.assertEqual(guide["primary"]["kind"], AttendanceRecord.BREAK_START)
        self.assertEqual(
            guide["say"],
            "Break taken so far: 15 min. The 13:00 - 14:00 window is open if you need another.")

    def test_a_used_break_says_nothing_outside_the_window(self):
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        self.punch(AttendanceRecord.BREAK_START, 9, 30)
        self.punch(AttendanceRecord.BREAK_END, 9, 45)
        freeze_clock(self, at(self.today, 11, 0))
        self.assertEqual(services.day_guide(self.employee)["say"], "")

    def test_skipping_the_break_costs_nothing(self):
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        self.punch(AttendanceRecord.CHECK_OUT, 17, 0)
        detail = services.day_detail(self.employee, self.today)
        self.assertEqual(detail["net"], "8h 00m")
        self.assertEqual(services.day_guide(self.employee)["state"], "done")

    def test_the_closed_day_says_what_the_number_does_not(self):
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        self.punch(AttendanceRecord.CHECK_OUT, 17, 2)
        freeze_clock(self, at(self.today, 17, 30))
        guide = services.day_guide(self.employee)
        self.assertEqual(guide["big"]["value"], "17:02")
        self.assertEqual(guide["line"], "You checked out on time")
        self.assertIsNone(guide["primary"])

    def test_the_five_minute_reminder_is_a_sentence_on_the_page(self):
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        freeze_clock(self, at(self.today, 12, 56))
        page = self.client.get("/me")
        self.assertContains(page, "Your break window opens in 5 minutes")
        self.assertContains(page, "Start break")

    def test_no_field_in_the_app_is_a_native_time_control(self):
        # The browser's own time control printed 03:30 PM in a page that is 24-hour
        # everywhere else, so no template hands a time to the browser any more.
        for template in pathlib.Path("attendance/templates/attendance").glob("*.html"):
            source = template.read_text()
            self.assertNotIn('type="time"', source, template.name)
        for script in pathlib.Path("attendance/static/js").glob("*.js"):
            self.assertNotIn("type=\\'time\\'", script.read_text(), script.name)

    def test_a_punch_with_no_scan_never_says_the_check_took_too_long(self):
        response = post_json(self.client, "/api/punch", {"kind": AttendanceRecord.CHECK_IN})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["reason"], "no_scan")
        self.assertEqual(response.json()["message"], "Look at the camera to confirm it is you.")

    def test_a_rest_day_hides_the_buttons_and_says_there_is_nothing_to_punch(self):
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00", grace=5,
                     working_day=False)
        freeze_clock(self, at(self.today, 9, 0))
        guide = services.day_guide(self.employee)
        self.assertIsNone(guide["primary"])
        self.assertEqual(guide["secondary"], [])
        self.assertEqual(guide["big"]["label"], "Rest day")
        self.assertEqual(guide["say"], "There is nothing to punch today.")
        page = self.client.get("/me")
        self.assertNotContains(page, 'data-kind="check_in"')
        self.assertNotContains(page, 'data-kind="break_start"')

    def test_the_kiosk_panel_offers_nothing_on_a_rest_day(self):
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00", grace=5,
                     working_day=False)
        panel = services.punch_panel(self.employee)
        self.assertIsNone(panel["primary"])
        self.assertEqual(panel["secondary"], [])
        self.assertEqual(panel["note"], "Today is a rest day, so there is nothing to punch.")

    def test_two_breaks_are_recorded_separately_and_added_up(self):
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        self.punch(AttendanceRecord.BREAK_START, 10, 0)
        self.punch(AttendanceRecord.BREAK_END, 10, 20)
        self.punch(AttendanceRecord.BREAK_START, 13, 10)
        self.punch(AttendanceRecord.BREAK_END, 13, 40)
        freeze_clock(self, at(self.today, 15, 0))
        state = services.punch_state(self.employee)
        self.assertEqual(len(state["breaks"]), 2)
        self.assertEqual(state["break_minutes"], 50)
        guide = services.day_guide(self.employee)
        facts = {row["k"]: row["v"] for row in guide["facts"]}
        self.assertEqual(facts.get("Break"), "10:00 - 10:20, 13:10 - 13:40")
        self.assertEqual(facts.get("Break total"), "50 min")
        # The hours come off the sum: 09:00 to 15:00 is six hours, less fifty minutes.
        recs = services.day_records(self.employee)
        day_facts = services._day_facts(recs, at(self.today, 15, 0), live=True)
        self.assertEqual(day_facts["net_seconds"], 6 * 3600 - 50 * 60)

    def test_a_break_under_the_minimum_beside_a_counted_one_keeps_its_time_in_the_hours(self):
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        self.punch(AttendanceRecord.BREAK_START, 10, 0)
        self.punch(AttendanceRecord.BREAK_END, 10, 3)
        self.punch(AttendanceRecord.BREAK_START, 13, 10)
        self.punch(AttendanceRecord.BREAK_END, 13, 30)
        freeze_clock(self, at(self.today, 15, 0))
        state = services.punch_state(self.employee)
        self.assertEqual(state["break_minutes"], 20)
        recs = services.day_records(self.employee)
        day_facts = services._day_facts(recs, at(self.today, 15, 0), live=True)
        self.assertEqual(day_facts["net_seconds"], 6 * 3600 - 20 * 60)

    def test_check_out_is_not_the_big_button_in_the_middle_of_the_shift(self):
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        freeze_clock(self, at(self.today, 11, 0))
        guide = services.day_guide(self.employee)
        self.assertIsNone(guide["primary"])
        self.assertIn({"kind": AttendanceRecord.CHECK_OUT, "label": "Check out"},
                      guide["secondary"])
        # The page still carries the button, just not as the big one.
        page = self.client.get("/me")
        self.assertContains(page, 'data-kind="check_out"')

    def test_check_out_becomes_the_big_button_when_the_shift_is_ending(self):
        self.punch(AttendanceRecord.CHECK_IN, 9, 0)
        freeze_clock(self, at(self.today, 16, 45))
        self.assertIsNone(services.day_guide(self.employee)["primary"])
        freeze_clock(self, at(self.today, 16, 51))
        self.assertEqual(services.day_guide(self.employee)["primary"]["kind"],
                         AttendanceRecord.CHECK_OUT)


class OwnerEarlyLeaveCardTests(TestCase):
    """The owner's side of leaving early: a card of its own, and no punch written by a yes."""

    def setUp(self):
        self.owner = Client()
        login_owner(self.owner)
        self.employee, password = make_employee()
        self.today = timezone.localdate()
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00", grace=5)

    def test_the_dashboard_lists_a_leaving_early_request_apart_from_punch_fixes(self):
        FixRequest.objects.create(employee=self.employee, kind=FixRequest.EARLY_LEAVE,
                                  reason="doctor", leave_at=dt.time(15, 30))
        page = self.owner.get("/admin")
        self.assertContains(page, "Leaving early")
        self.assertContains(page, "15:30")
        self.assertContains(page, "Doctor")
        # It is not in the punch-fix card, which is about records that already exist.
        self.assertEqual(services.fix_request_rows(pending_only=True), [])

    def test_an_approved_early_leave_is_never_counted_as_a_punch_fix(self):
        fix = FixRequest.objects.create(employee=self.employee, kind=FixRequest.EARLY_LEAVE,
                                        reason="family", leave_at=dt.time(16, 0))
        post_json(self.owner, f"/api/fix/{fix.id}/decide", {"approve": True})
        self.assertEqual(services.fix_request_rows(answered_only=True), [])
        answered = services.fix_request_rows(answered_only=True, kind=FixRequest.EARLY_LEAVE)
        self.assertEqual(answered[0]["status"], FixRequest.APPROVED)
        self.assertEqual(answered[0]["leave_at"], "16:00")


class CountsAndTenseTests(TestCase):
    """The small words: a count of one, and a start time that has already passed."""

    def setUp(self):
        self.today = timezone.localdate()
        self.employee, password = make_employee()
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00", grace=5)
        self.client = Client()
        self.client.post("/login", {"username": self.employee.username, "password": password})

    def test_one_worked_day_reads_one_day(self):
        freeze_clock(self, at(self.today, 12, 0))
        AttendanceRecord.objects.create(
            employee=self.employee, kind=AttendanceRecord.CHECK_IN,
            recorded_at=at(self.today, 9, 0), score=0.9,
            shift_start=dt.time(9, 0), shift_end=dt.time(17, 0), grace_minutes=5,
        )
        page = self.client.get("/me/week")
        self.assertContains(page, "1 day ·")
        self.assertNotContains(page, "1 days")

    def test_two_worked_days_read_two_days(self):
        freeze_clock(self, at(self.today, 12, 0))
        for day in (self.today, self.today - dt.timedelta(days=1)):
            AttendanceRecord.objects.create(
                employee=self.employee, kind=AttendanceRecord.CHECK_IN,
                recorded_at=at(day, 9, 0), score=0.9,
                shift_start=dt.time(9, 0), shift_end=dt.time(17, 0), grace_minutes=5,
            )
        self.assertContains(self.client.get("/me/week"), "2 days ·")

    def test_the_owner_headcount_says_one_employee(self):
        owner = Client()
        login_owner(owner)
        page = owner.get("/admin")
        self.assertContains(page, "1</b> <span data-stat-word=\"employees\">employee</span>")

    def test_before_the_shift_it_starts_and_after_it_started(self):
        freeze_clock(self, at(self.today, 8, 52))
        self.assertEqual(services.day_guide(self.employee)["big"]["label"],
                         "Your shift starts at 09:00")
        freeze_clock(self, at(self.today, 9, 40))
        self.assertEqual(services.day_guide(self.employee)["big"]["label"],
                         "Your shift started at 09:00")

    def test_the_countdown_is_as_long_as_the_break_window(self):
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00", grace=5)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 9, 0)):
            services.record_punch(self.employee.id, AttendanceRecord.CHECK_IN, 0.9)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 13, 10)):
            services.record_punch(self.employee.id, AttendanceRecord.BREAK_START, 0.9)
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 13, 10)):
            guide = services.day_guide(self.employee)
        # The window is 13:00-14:00, so the countdown is a full hour and says so.
        self.assertEqual(guide["countdown"]["total_seconds"], 60 * 60)
        self.assertEqual(guide["break_minutes"], 60)
        self.assertEqual(guide["big"]["label"], "left of your 60-minute break")
        self.assertEqual(guide["countdown"]["ends_at"], "14:10")


class CameraFailureTests(TestCase):
    """The camera says why it did not start, and never opens before it has a picture."""

    def setUp(self):
        self.today = timezone.localdate()
        self.employee, password = make_employee()
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00", grace=5)
        self.client = Client()
        self.client.post("/login", {"username": self.employee.username, "password": password})
        self.page = pathlib.Path("attendance/templates/attendance/me.html").read_text()
        self.script = pathlib.Path("attendance/static/js/me.js").read_text()

    def test_the_status_line_sits_under_the_button_that_was_tapped(self):
        button = self.page.index('id="calm-primary"')
        message = self.page.index('id="calm-msg"')
        links = self.page.index('class="calm-links"')
        self.assertLess(button, message)
        self.assertLess(message, links)

    def test_no_leftover_scan_sentence(self):
        self.assertNotIn("That is you", self.script)
        self.assertNotIn("That is you", self.page)

    def test_the_panel_opens_only_once_a_stream_is_live(self):
        started = self.script.index("await scanner.start()")
        shown = self.script.index("if (slot) slot.hidden = false")
        self.assertLess(started, shown)

    def test_each_camera_failure_is_named(self):
        for phrase in ("blocked the camera", "No camera on this device",
                       "in use by another app", "localhost or https"):
            self.assertIn(phrase, self.script, phrase)

    def test_the_panel_button_is_close_when_there_is_no_picture(self):
        self.assertIn("'Close'", self.script)


class MePagesTests(TestCase):
    """The employee's own area is four pages in the sidebar, not folds under the card."""

    def setUp(self):
        self.today = timezone.localdate()
        self.employee, password = make_employee()
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00", grace=5)
        self.client = Client()
        self.client.post("/login", {"username": self.employee.username, "password": password})

    def test_the_sidebar_offers_the_four_pages(self):
        page = self.client.get("/me")
        for href, label in (("/me", "My attendance"), ("/me/week", "My week"),
                            ("/me/days-off", "Days off"), ("/me/punches", "My punches")):
            self.assertContains(page, 'href="%s"' % href)
            self.assertContains(page, label)

    def test_the_card_has_nothing_folded_under_it(self):
        page = self.client.get("/me")
        self.assertNotContains(page, "Open the week")
        self.assertNotContains(page, "<details")
        self.assertNotContains(page, "calm-week-panel")

    def test_every_page_answers_and_marks_its_own_row(self):
        for path, label in (("/me", "My attendance"), ("/me/week", "My week"),
                            ("/me/days-off", "Days off"), ("/me/punches", "My punches")):
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, 'class="active" href="%s"' % path)
            self.assertContains(page, '<div class="page-title">%s</div>' % label)

    def test_the_week_page_carries_the_whole_week(self):
        page = self.client.get("/me/week")
        self.assertContains(page, "Your week")
        self.assertContains(page, 'class="week"')
        # The day search stays on this page instead of jumping back to the card.
        self.assertContains(page, 'action="/me/week"')
        self.assertContains(page, 'id="week-jump"')

    def test_the_week_page_can_still_be_asked_for_another_week(self):
        back = (self.today - dt.timedelta(days=7)).isoformat()
        page = self.client.get("/me/week?week=" + back)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Your week")
        # A week behind today has somewhere to go forward to, and the arrow stays here.
        self.assertContains(page, 'href="/me/week?week=')

    def test_the_punches_page_lists_todays_punches_and_offers_the_fix(self):
        AttendanceRecord.objects.create(
            employee=self.employee, kind=AttendanceRecord.CHECK_IN,
            recorded_at=at(self.today, 9, 0), score=0.8,
        )
        page = self.client.get("/me/punches")
        self.assertContains(page, "Today's punches")
        self.assertContains(page, 'id="punch-list"')
        self.assertContains(page, ">Fix</button>")

    def test_the_days_off_page_holds_the_form_and_the_requests(self):
        page = self.client.get("/me/days-off")
        self.assertContains(page, 'id="leave-form"')
        self.assertContains(page, 'id="leave-list"')

    def test_the_card_sends_a_punch_fix_to_its_own_page(self):
        page = self.client.get("/me")
        self.assertContains(page, 'href="/me/punches"')

    def test_no_page_prints_a_template_comment(self):
        # A {# ... #} comment that spans two lines is printed on the page instead of being
        # dropped, and it reads as leaked code at the bottom of the screen.
        for path in ("/me", "/me/week", "/me/days-off", "/me/punches"):
            self.assertNotContains(self.client.get(path), "{#")

    def test_the_four_pages_are_for_the_signed_in_employee_only(self):
        anonymous = Client()
        for path in ("/me", "/me/week", "/me/days-off", "/me/punches"):
            response = anonymous.get(path)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/login?next=", response["Location"])


class BreakWindowPrimaryTests(TestCase):
    """An open break window makes Start break the big button.

    The card prints the hours the day was started under, so the guide has to decide from
    those same hours. It used to decide from the saved schedule while printing the frozen
    one, and the two could disagree: his card said the window was open and the button said
    Check out.
    """

    def setUp(self):
        self.today = timezone.localdate()
        self.employee, password = make_employee()
        # The schedule saved now is not the schedule this day started with.
        set_schedule(self.today.weekday(), "09:00", "17:00", "13:00", "14:00", grace=5)
        self.client = Client()
        self.client.post("/login", {"username": self.employee.username, "password": password})

    def start_day(self, window=("04:33", "05:33"), at_clock=(0, 8)):
        AttendanceRecord.objects.create(
            employee=self.employee, kind=AttendanceRecord.CHECK_IN,
            recorded_at=at(self.today, *at_clock), score=0.8,
            shift_start=dt.time(0, 0), shift_end=dt.time(7, 0),
            break_start=dt.time(*[int(x) for x in window[0].split(":")]),
            break_end=dt.time(*[int(x) for x in window[1].split(":")]),
            grace_minutes=5,
        )

    def guide_at(self, hour, minute):
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, hour, minute)):
            return services.day_guide(self.employee)

    def test_the_window_being_open_makes_start_break_the_big_button(self):
        self.start_day()
        guide = self.guide_at(4, 36)
        self.assertEqual(guide["primary"]["kind"], AttendanceRecord.BREAK_START)
        self.assertEqual(guide["reminder"]["kind"], "break_open")

    def test_a_page_opened_mid_window_does_not_need_the_earlier_reminder(self):
        # Nothing ran at 04:28. The page is asked for the first time three minutes into the
        # window, and it still says what is true now.
        self.start_day()
        self.assertEqual(self.guide_at(4, 28)["reminder"]["kind"], "break_soon")
        guide = self.guide_at(4, 36)
        self.assertEqual(guide["primary"]["label"], "Start break")
        self.assertEqual(guide["reminder"]["text"], "Your break window is open")

    def test_the_big_button_goes_away_when_the_window_closes(self):
        # 05:40 is still an hour and twenty minutes from the end of a 00:00 - 07:00 shift,
        # so no punch is due: nothing is promoted, and Check out sits beside the big button.
        self.start_day()
        self.assertEqual(self.guide_at(5, 32)["primary"]["kind"], AttendanceRecord.BREAK_START)
        guide = self.guide_at(5, 40)
        self.assertIsNone(guide["primary"])
        self.assertIn({"kind": AttendanceRecord.CHECK_OUT, "label": "Check out"},
                      guide["secondary"])

    def test_a_taken_break_leaves_end_break_as_the_big_button(self):
        self.start_day()
        AttendanceRecord.objects.create(
            employee=self.employee, kind=AttendanceRecord.BREAK_START,
            recorded_at=at(self.today, 4, 40), score=0.8,
        )
        self.assertEqual(self.guide_at(4, 45)["primary"]["kind"], AttendanceRecord.BREAK_END)

    def test_the_card_and_the_button_read_the_same_hours(self):
        self.start_day()
        guide = self.guide_at(4, 36)
        self.assertEqual(guide["break_window"], "04:33 - 05:33")
        self.assertEqual(guide["facts"][1]["v"], "04:33 - 05:33")

    def test_the_page_itself_shows_start_break_inside_the_window(self):
        self.start_day()
        with mock.patch("attendance.services.timezone.now", return_value=at(self.today, 4, 36)):
            page = self.client.get("/me")
        self.assertContains(page, 'data-kind="break_start"')
        self.assertContains(page, "Your break window is open")
