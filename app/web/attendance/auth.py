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


def is_admin(request):
    return request.session.get("is_admin") is True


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
