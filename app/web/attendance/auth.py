import hmac
from functools import wraps
from urllib.parse import quote

from django.conf import settings
from django.core import signing
from django.http import JsonResponse
from django.shortcuts import redirect

# The employee's own identity lives in its own signed cookie instead of the Django
# session. One browser can then hold an owner and an employee at the same time, which is
# how the dashboard and My attendance are actually used, and signing in as one no longer
# destroys the other. The value is the employee id, signed with SECRET_KEY like Django's
# own session cookie, and it expires with SESSION_COOKIE_AGE.
EMPLOYEE_COOKIE = "facegate_employee"
EMPLOYEE_SALT = "facegate-employee"
EMPLOYEE_MAX_AGE = settings.SESSION_COOKIE_AGE


def remember_employee(response, employee_id):
    """Sign one employee in on this browser."""
    response.set_cookie(
        EMPLOYEE_COOKIE,
        signing.dumps(int(employee_id), salt=EMPLOYEE_SALT),
        max_age=EMPLOYEE_MAX_AGE,
        httponly=True,
        samesite="Lax",
        secure=bool(settings.SESSION_COOKIE_SECURE),
        path="/",
    )
    return response


def forget_employee(response):
    """Sign the employee out and leave the owner's session untouched."""
    response.delete_cookie(EMPLOYEE_COOKIE, path="/")
    return response


def _employee_id(request):
    raw = request.COOKIES.get(EMPLOYEE_COOKIE)
    if not raw:
        return None
    try:
        return int(signing.loads(raw, salt=EMPLOYEE_SALT, max_age=EMPLOYEE_MAX_AGE))
    except (signing.BadSignature, ValueError, TypeError):
        return None


def credentials_ok(username, password):
    user_ok = hmac.compare_digest(username.encode(), settings.ADMIN_USERNAME.encode())
    pass_ok = hmac.compare_digest(password.encode(), settings.ADMIN_PASSWORD.encode())
    return user_ok and pass_ok


def next_url(request, fallback):
    """The ?next= target, but only when it is a path on this site."""
    nxt = request.GET.get("next", "")
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else fallback


def is_admin(request):
    return request.session.get("is_admin") is True


def current_employee(request):
    """The signed-in employee, if this browser carries one and they are still active."""
    from .models import Employee

    employee_id = _employee_id(request)
    if not employee_id:
        return None
    return Employee.objects.filter(id=employee_id, active=True).first()


def admin_page(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not is_admin(request):
            return redirect(f"/admin/login?next={quote(request.get_full_path())}")
        return view(request, *args, **kwargs)

    return wrapper


def admin_api(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not is_admin(request):
            return JsonResponse({"error": "unauthorized"}, status=401)
        return view(request, *args, **kwargs)

    return wrapper


def employee_api(view):
    """Like employee_page, but answers an API call with JSON instead of a login page.

    A redirect here used to be followed by fetch and arrive as HTML with status 200, so
    the page read "signed out" as "success" and reloaded into the sign-in page.
    """

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if current_employee(request) is None:
            return JsonResponse(
                {"error": "unauthorized", "message": "Your session ended. Sign in again."},
                status=401,
            )
        return view(request, *args, **kwargs)

    return wrapper


def employee_page(view):
    """Guards the pages an employee opens about themselves.

    There is no employee id in those URLs: the page reads the session, so one employee
    cannot open another employee's month by changing a number.
    """

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if current_employee(request) is None:
            return redirect(f"/login?next={quote(request.get_full_path())}")
        return view(request, *args, **kwargs)

    return wrapper
