FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
RUN DJANGO_SECRET_KEY=build-only ADMIN_PASSWORD=build-only POSTGRES_USER=build-only POSTGRES_PASSWORD=build-only python manage.py collectstatic --noinput
EXPOSE 8000
# Wait for Postgres by retrying migrate, then serve.
CMD ["sh", "-c", "until python manage.py migrate --noinput; do echo 'waiting for database...'; sleep 3; done; exec gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 2 --timeout 60"]
