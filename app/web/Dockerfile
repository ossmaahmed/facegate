FROM python:3.11-slim

RUN apt-get update \
    && apt-get install --only-upgrade --no-install-recommends -y \
        libc6 libc-bin libssl3t64 openssl openssl-provider-legacy libzstd1 login passwd \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
# Upgrade the copies of wheel and jaraco.context bundled inside setuptools.
RUN python -m pip install --upgrade setuptools==80.10.2 \
    && python -m pip install -r requirements.txt

COPY . .

# collectstatic imports settings, which refuses to start without these.
RUN DJANGO_SECRET_KEY=build-only \
    ADMIN_PASSWORD=build-only \
    POSTGRES_USER=build-only \
    POSTGRES_PASSWORD=build-only \
    python manage.py collectstatic --noinput

RUN groupadd --system app && useradd --system --gid app --home-dir /app app \
    && chown -R app:app /app
USER app

EXPOSE 8000

# Wait for Postgres by retrying migrate, then serve.
CMD ["sh", "-c", "until python manage.py migrate --noinput; do echo 'waiting for database...'; sleep 3; done; exec gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 2 --timeout 60"]
