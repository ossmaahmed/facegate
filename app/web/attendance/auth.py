import hmac
from functools import wraps
from urllib.parse import quote

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import redirect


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
    """The signed-in employee, if the session belongs to one and they are still active."""
    from .models import Employee

    employee_id = request.session.get("employee_id")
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
