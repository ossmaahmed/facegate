# FaceGate

Face recognition attendance. An employee stands in front of the kiosk screen, the camera
matches their face, and the system records the check-in or check-out with the time,
flags late arrivals, and shows the owner who is in right now.

This repository is **stage 1** of the project: the application itself, running locally with
Docker Compose. CI, Kubernetes and monitoring come next.

![Dashboard](docs/screenshots/dashboard.png)

## What it does

- **Kiosk** (`/kiosk`) — full-screen camera view. Scanning runs continuously, so nobody has
  to press anything: a recognised face shows a card with the name, the action and the time.
- **Enroll** (`/enroll`) — add an employee with a name and one photo, from the webcam or an
  upload. Only the 512-dimension face embedding is stored, never the photo.
- **Dashboard** (`/admin`) — who is in right now, who arrived late, who is absent, each
  person's timeline for the day, and a per-day history picker. Refreshes itself every 30s.
- **Attendance rule** — the first scan of a local day is a check-in, the next a check-out,
  and so on. A scan inside the cooldown window (60s by default) does not flip the state, so
  a double tap cannot record a checkout nobody asked for.

## Architecture

```mermaid
flowchart LR
  browser([Browser]) -->|:8080| gateway[gateway<br/>nginx]
  gateway --> web[web<br/>Django + gunicorn]
  web --> face[face-service<br/>FastAPI + InsightFace]
  web --> db[(postgres)]
  face --> db
```

Only the gateway publishes a port. The face service is never reachable from the browser;
it sits on the internal `app` network with the web app and on `data` with Postgres.

| Service | Stack | Port | Responsibility |
| --- | --- | --- | --- |
| `gateway` | nginx 1.27 | 8080 (host) | Single entry point, TLS termination later, proxies to `web` only |
| `web` | Django 4.2 + gunicorn | 8000 (internal) | Pages, owner session, attendance rules, owns the database schema |
| `face-service` | FastAPI + InsightFace `buffalo_l` (CPU) | 8001 (internal) | Turns a photo into an embedding, matches it against enrolled faces |
| `postgres` | Postgres 16 | 5432 (internal) | Employees, attendance records, audit log |

`web` and `face-service` both write to Postgres: Django owns the schema, and the face service
only ever updates the `employees.embedding` column.

## Quick start

Requires Docker Desktop (or Docker Engine with the Compose plugin).

```bash
git clone https://github.com/ossmaahmed/facegate.git
cd facegate/app
cp .env.example .env      # then edit ADMIN_PASSWORD at least
make up                   # or: docker compose up -d --build
```

The first build downloads the InsightFace `buffalo_l` model (~300 MB) and can take a few
minutes. `docker compose ps` shows every container as `healthy` when the stack is ready.

| URL | What |
| --- | --- |
| http://localhost:8080/ | Kiosk (the root redirects to `/kiosk`) |
| http://localhost:8080/admin | Dashboard, owner login |
| http://localhost:8080/enroll | Add an employee (needs the owner login) |
| http://localhost:8080/health | Health check |

Log in with `ADMIN_USERNAME` / `ADMIN_PASSWORD` from your `.env`.

First run: open `/admin`, log in, add one employee with a clear front-facing photo, then go
to `/kiosk` and look at the camera.

## Configuration

Everything is environment-driven; `.env.example` documents the full list. The ones that
change behaviour:

| Variable | Default | Meaning |
| --- | --- | --- |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | `admin` / `admin-local-change-me` | Owner login |
| `DJANGO_SECRET_KEY` | local dev value | Signing key. Must be set to a random value anywhere but a laptop |
| `ALLOWED_HOSTS` | `*` | Hostnames Django answers for. Set the real host list in production |
| `CSRF_TRUSTED_ORIGINS` | `http://localhost:8080,http://127.0.0.1:8080` | Origins allowed to post forms. Add the LAN address if the kiosk runs on another device |
| `TIME_ZONE` | `Africa/Cairo` | Timezone used for the working day and the late cut-off |
| `WORK_START` | `09:00` | Start of the working day, local time |
| `LATE_GRACE_MINUTES` | `0` | Minutes after `WORK_START` before an arrival counts as late |
| `ATTENDANCE_COOLDOWN_SECONDS` | `60` | A repeat scan inside this window is ignored |
| `MATCH_THRESHOLD` | `0.45` | Cosine similarity cut-off. Raise to be stricter, lower if people are missed |
| `GATEWAY_PORT` | `8080` | Host port for the gateway |

## Local development

`docker-compose.override.yml` loads automatically and is development-only. It turns on
`DJANGO_DEBUG` (real tracebacks instead of a generic error page), publishes `web` on 8000 and
`face-service` on 8001 so you can call them directly, and mounts the source into both
containers so they run in reload mode:

- `web` runs Django's development server and picks up view, template, CSS and JS changes on save.
- `face-service` runs `uvicorn --reload` and restarts its worker on save. The face model is
  loaded at startup, so it needs a few seconds to answer again after a restart.

A code change needs no rebuild. Rebuild only when `requirements.txt` or a Dockerfile changes:

```bash
docker compose up -d --build
```

Run the production-shaped stack instead (no mounts, no reload, gunicorn behind nginx):

```bash
docker compose -f docker-compose.yml up -d --build
```

Useful commands:

```bash
make up        # build and start
make ps        # container health
make logs      # follow logs
make test      # Django test suite inside the container
make reset     # stop and delete the database volume
```

## API

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| `POST` | `/api/verify` | CSRF | `{image_b64}` → match, employee, kind, time, late |
| `POST` | `/api/enroll` | owner session | `{name, image_b64}` → create an employee and store the embedding |
| `GET` | `/api/admin/summary?date=YYYY-MM-DD` | owner session | Totals, who is in, late, absent, per-person log |
| `GET` | `/api/employees` | owner session | Employee list |
| `POST` | `/api/employees/{id}/deactivate` \| `/activate` | owner session | Toggle an employee |
| `GET` | `/health` | none | Database reachability |

`/api/verify` always answers with a `reason` so the kiosk can say something specific:
`match`, `no_face`, `no_match`, `no_employees`, `inactive`, `face_service_down`.

## Tests

```bash
make test
```

25 tests cover the owner login (including the CSRF origin regression), enrollment
rollback, the check-in/check-out toggle, the cooldown, the late rule, deactivated
employees, the face service being down, and the dashboard summary. The face service is
mocked, so the suite needs no camera and no model.

## Troubleshooting

**Login returns 403 "CSRF verification failed".** Django rejects a form post when the
browser's `Origin` does not match the host it sees. Keep `CSRF_TRUSTED_ORIGINS` in `.env` in
step with the address you actually open, including the port.

**502 Bad Gateway.** Either `web` is not healthy yet (`docker compose ps`), or nginx is still
pointing at an old container address. The gateway resolves `web` per request through Docker
DNS, so a rebuild is picked up within 10 seconds.

**"Face not recognised" for everyone.** Check the dashboard: if no employee has been
enrolled, the kiosk says "No one is enrolled yet". Otherwise the photo and the live frame
differ too much (light, angle, glasses) — lower `MATCH_THRESHOLD` to `0.35` and retry, or
re-enroll with a better photo.

**Camera does not open.** Browsers only allow the camera on `localhost` or HTTPS. Opening
`http://192.168.x.x:8080` from another device needs HTTPS, or the browser blocks the camera.

**Uploading a photo fails.** Uploads are downscaled in the browser before they are sent; if
a very large file still fails, the server's upload limit is the cause
(`DATA_UPLOAD_MAX_MEMORY_SIZE`, 12 MB).

**First build is slow.** The InsightFace model is baked into the image on purpose, so
requests never wait on a download.

## Limitations

- **No liveness detection.** A printed photo or a phone screen can fool the camera. This is
  an educational project, not a security product.
- The owner login is a single shared username and password from the environment, with no
  rate limiting.
- The kiosk assumes one camera and one screen. Multi-site needs a site column on the records.
- Local HTTP only; put it behind TLS before exposing it to a network.

## Roadmap

1. **This stage** — application, local Docker Compose, tests. ✅
2. CI: GitHub Actions, image build, Trivy scan, push to ECR.
3. Kubernetes: namespace, deployments, HPA on `face-service`, Argo CD.
4. Monitoring: Prometheus and Grafana on verify latency, match rate and attendance counts.

## License

MIT — see [LICENSE](../LICENSE).
