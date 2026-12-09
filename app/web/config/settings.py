import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def env(name, default=None, required=False):
    value = os.environ.get(name, default)
    if required and not value:
        raise RuntimeError(f"Environment variable {name} is required")
    return value


def env_int(name, default):
    try:
        return int(env(name, str(default)))
    except (TypeError, ValueError):
        raise RuntimeError(f"Environment variable {name} must be an integer")


def env_list(name, default=""):
    return [item.strip() for item in (env(name, default) or "").split(",") if item.strip()]


SECRET_KEY = env("DJANGO_SECRET_KEY", required=True)
DEBUG = env("DJANGO_DEBUG", "false").lower() == "true"

# Local development reaches the app through the gateway on :8080. Production must
# replace this with the real host list.
ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", "*")

# Browsers send an Origin header on every POST. Django rejects the request when that
# origin does not match the Host it sees, which is what made the owner login return 403
# behind the gateway. Keep the local origins trusted by default so a fresh clone works.
CSRF_TRUSTED_ORIGINS = env_list(
    "CSRF_TRUSTED_ORIGINS",
    "http://localhost:8080,http://127.0.0.1:8080,http://localhost:8000,http://127.0.0.1:8000",
)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.staticfiles",
    "attendance",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": ["django.template.context_processors.request"]},
    }
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("POSTGRES_DB", "facegate"),
        "USER": env("POSTGRES_USER", required=True),
        "PASSWORD": env("POSTGRES_PASSWORD", required=True),
        "HOST": env("POSTGRES_HOST", "postgres"),
        "PORT": env("POSTGRES_PORT", "5432"),
    }
}

# Sessions are stored in signed cookies, so there is no session table to manage.
SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
TIME_ZONE = env("TIME_ZONE", "Africa/Cairo")
USE_TZ = True
LANGUAGE_CODE = "en-us"

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

# FaceGate settings
FACE_SERVICE_URL = env("FACE_SERVICE_URL", "http://face-service:8001")
ADMIN_USERNAME = env("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = env("ADMIN_PASSWORD", required=True)
WORK_START = env("WORK_START", "09:00")  # HH:MM local time
LATE_GRACE_MINUTES = env_int("LATE_GRACE_MINUTES", 0)

# A photo posted from the kiosk camera or uploaded from a phone. Django rejects any
# request body over DATA_UPLOAD_MAX_MEMORY_SIZE with a bare 400 before the view runs,
# and a 12 MP phone photo is ~5 MB once base64-encoded, so this has to sit above it.
MAX_IMAGE_B64_BYTES = env_int("MAX_IMAGE_B64_BYTES", 8 * 1024 * 1024)
# A scan sends a burst of frames so the face-service can see a blink. Fourteen frames at
# 220 ms is about three seconds, which is long enough for a blink that starts late.
LIVENESS_FRAMES = env_int("LIVENESS_FRAMES", 16)
DATA_UPLOAD_MAX_MEMORY_SIZE = env_int("DATA_UPLOAD_MAX_MEMORY_SIZE", 12 * 1024 * 1024)
FILE_UPLOAD_MAX_MEMORY_SIZE = DATA_UPLOAD_MAX_MEMORY_SIZE

# One face scan flips check-in to check-out. Without a cooldown a double tap, or the
# auto-scan catching the same person twice, records a checkout nobody asked for.
ATTENDANCE_COOLDOWN_SECONDS = env_int("ATTENDANCE_COOLDOWN_SECONDS", 60)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "plain"}},
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
}
