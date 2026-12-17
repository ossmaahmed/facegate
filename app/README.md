# The FaceGate application

Face recognition attendance. An employee stands in front of the kiosk screen, the camera
matches their face, they pick the punch they want, and the record is written with its time,
its late flag and the hours that follow from it.

This folder is the application: four services that run with Docker Compose on a laptop. The
AWS side of the project (Terraform, Jenkins, Argo CD, monitoring, the HTTPS front door) is in
the folders beside this one; start at the [root README](../README.md).

![Owner dashboard](docs/screenshots/dashboard.png)

## What it does

| Surface | URL | Who | What |
| --- | --- | --- | --- |
| Kiosk | `/kiosk` | everyone at the door | Full-screen camera, scanning continuously. A recognised face opens the punch panel; the person taps check in, break start, break end or check out. A match alone records nothing. |
| Enroll | `/enroll` | owner | Add an employee with a name and one photo, from the webcam or an upload. Only the 512-dimension face embedding is stored, never the photo. |
| Dashboard | `/admin` | owner | On site now, late today, absent, employees; the day log with status, first check-in, break, check-out, net hours and overtime; a picker for any past day. |
| Schedule | `/schedule` | owner | Shift start and end, the break window, and off days, per weekday. The employee page reads it live. |
| Archive | `/admin/archive` | owner | Deleted employees, with their attendance history kept readable. |
| Employee sign-in | `/login` then `/me` | employee | One card with the next action and a running break timer, plus my week, days off and my punches. |
| Requests | `/me`, `/admin` | both | An employee asks for a punch to be corrected or a day off; the owner approves or declines; both sides keep the history. |

The rules live in the code rather than in somebody's memory: a scan before the check-in
window opens is refused, an arrival after the shift start plus the grace period is late, the
punch panel only offers what is legal at that moment, and a check-out nobody made is closed
and flagged instead of left open.

## How a punch is recorded

1. The kiosk posts a burst of frames to `/api/verify`.
2. A match returns a short-lived token that names the employee. Nothing is written yet.
3. With `LIVENESS=on`, `/api/turn` has to accept the head turn before the token is usable.
4. `/api/panel` draws the punches that are legal for that employee at that moment.
5. The person taps one, and `/api/punch` writes it with the token.

So the face decides who, and the person decides what. A photo that fools the camera still
cannot choose a punch on somebody else's behalf without that token.

## Services

| Service | Stack | Port | Responsibility |
| --- | --- | --- | --- |
| `gateway` | nginx 1.30 (alpine) | 8080 on the host | The only published port: proxies to `web`, adds gzip and security headers, answers `/nginx-health` |
| `web` | Django 5.2, gunicorn 22, Python 3.11 | 8000, internal | Pages, sessions, attendance rules, the database schema, static files through whitenoise |
| `face-service` | FastAPI, InsightFace `buffalo_l` on CPU, onnxruntime | 8001, internal | Turns a photo into an embedding, matches it, serves `/metrics` |
| `postgres` | Postgres 16 (alpine) | 5432, internal | Employees, attendance, schedule, leave and fix requests, audit log |

```mermaid
flowchart LR
  browser([Browser]) -->|:8080| gateway[gateway<br/>nginx]
  gateway --> web[web<br/>Django + gunicorn]
  web --> face[face-service<br/>FastAPI + InsightFace]
  web --> db[(postgres)]
  face --> db
```

Only the gateway publishes a port. The face service is never reachable from the browser: it
sits on the `app` network with the web app and on `data` with Postgres, and the web app is
the only thing that calls it. `web` and `face-service` both talk to Postgres, because Django
owns the schema and the face service only reads and writes the enrolled embedding.

## Quick start

Requires Docker Desktop, or Docker Engine with the Compose plugin.

```bash
git clone https://github.com/ossmaahmed/facegate.git
cd facegate/app
cp .env.example .env      # then set ADMIN_PASSWORD at least
make up                   # or: docker compose up -d --build
```

The first build downloads the InsightFace `buffalo_l` model (~300 MB) and takes a few
minutes. `docker compose ps` shows every container as `healthy` when the stack is ready.

| URL | What |
| --- | --- |
| <http://localhost:8080/> | Kiosk (the root redirects to `/kiosk`) |
| <http://localhost:8080/admin> | Owner dashboard |
| <http://localhost:8080/enroll> | Add an employee |
| <http://localhost:8080/login> | Employee sign-in |
| <http://localhost:8080/health> | Health check |

First run: open `/admin`, sign in with `ADMIN_USERNAME` / `ADMIN_PASSWORD` from `.env`, add
one employee with a clear front-facing photo, then open `/kiosk` and look at the camera.

## Configuration

Everything is environment-driven and `.env.example` documents the full list. The ones that
change behaviour:

| Variable | Default | Meaning |
| --- | --- | --- |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | `admin` / none | Owner login. `ADMIN_PASSWORD` has no working default: the app refuses to start without it |
| `DJANGO_SECRET_KEY` | none | Signing key, required. Use a random value anywhere but a laptop |
| `ALLOWED_HOSTS` | `*` | Hostnames Django answers for |
| `CSRF_TRUSTED_ORIGINS` | localhost:8080 and :8000 | Origins allowed to post forms. Add the address you actually open, including a LAN address or the HTTPS name |
| `TIME_ZONE` | `Africa/Cairo` | Timezone for the working day and the late cut-off |
| `WORK_START` | `09:00` | Start of the working day, local time |
| `LATE_GRACE_MINUTES` | `5` | Minutes after `WORK_START` before an arrival counts as late |
| `CHECKIN_EARLY_MINUTES` | `30` | How long before the shift a check-in is accepted |
| `MISSING_CHECKOUT_REMINDER_MINUTES` | `10` | How long after the shift ends before the employee is reminded about a missing check-out |
| `MATCH_THRESHOLD` | `0.45` | Cosine similarity cut-off. Raise to be stricter, lower if people are missed |
| `LIVENESS` | `off` | `on` asks for a head turn before the punch panel opens |
| `TURN_THRESHOLD` | `0.5` | How far the nose has to move, as a share of the face width, for a turn to count |
| `FACE_BACKEND` | `insightface` | `stub` gives deterministic fake embeddings, for tests only |
| `GATEWAY_PORT` | `8080` | Host port for the gateway |

## Development mode

`docker-compose.override.yml` loads automatically and is development-only. It turns on
`DJANGO_DEBUG`, publishes `web` on 8000 and `face-service` on 8001, and mounts the source
into both containers so they reload on save. A code change needs no rebuild; rebuild only
when `requirements.txt` or a Dockerfile changes.

Run the production-shaped stack instead (no mounts, no reload, gunicorn behind nginx):

```bash
docker compose -f docker-compose.yml up -d --build
```

Useful commands:

```bash
make up        # build and start
make ps        # container health
make logs      # follow logs
make test      # the Django test suite inside the container
make check     # Django's system checks
make reset     # stop and delete the database volume
```

## API

The pages are ordinary Django views. The kiosk, the employee page and the dashboard talk to
these JSON endpoints, all same-origin and CSRF protected:

| Group | Endpoints | Auth | Purpose |
| --- | --- | --- | --- |
| Verification | `POST /api/verify`, `POST /api/turn`, `POST /api/panel`, `POST /api/punch`, `POST /api/punch/undo` | token from the match | Match a face, judge a head turn, draw the punch panel, record or undo a punch |
| Employee | `GET /api/me/today`, `POST /api/me/fix`, `POST /api/me/early-leave` | employee session | Today's hours, a correction request, an early-leave request |
| Requests | `GET /api/leave`, `POST /api/leave/<id>/decide`, `/edit`, `/withdraw`, `GET /api/fix-requests`, `POST /api/fix/<id>/decide` | owner or employee, per action | Leave and punch-fix requests and their decisions |
| Owner | `GET /api/admin/summary?date=YYYY-MM-DD`, `GET /api/employees`, `POST /api/employees/<id>/<action>`, `GET`/`POST /api/schedule`, `POST /api/enroll` | owner session | The dashboard, the employee list, and the actions on one employee: deactivate, activate, rename, delete, reset-password, enroll, photo, photo/remove |
| Health | `GET /health` | none | Database reachability |

`/api/verify` always answers with a `reason`, so the kiosk can say something specific:
`match`, `no_face`, `no_match`, `no_employees`, `inactive`, `face_service_down`.

## Tests

```bash
make test
```

331 test methods in 43 test classes cover the owner and employee logins (including the CSRF
origin regression), enrollment and its rollback, the punch rules, the late rule, leave and
fix requests, the archive, deactivated employees, the face service being down, and the
dashboard summary. The face service is mocked, so the suite needs no camera and
no model. The face service has its own tests in `face-service/test_verify.py` and
`face-service/test_liveness.py` for matching and for the head-turn check.

## Troubleshooting

**Login returns 403 "CSRF verification failed".** Django rejects a form post when the
browser's `Origin` does not match the host it sees. Keep `CSRF_TRUSTED_ORIGINS` in `.env` in
step with the address you actually open, including the port.

**502 Bad Gateway.** Either `web` is not healthy yet (`docker compose ps`), or nginx is still
pointing at an old container address. The gateway resolves `web` per request through Docker
DNS, so a rebuild is picked up within 10 seconds.

**"Face not recognised" for everyone.** Check the dashboard: if nobody is enrolled, the kiosk
says so. Otherwise the photo and the live frame differ too much (light, angle, glasses):
lower `MATCH_THRESHOLD` to `0.35` and retry, or enroll again with a better photo.

**Camera does not open.** Browsers only allow the camera on `localhost` or HTTPS. Opening
`http://192.168.x.x:8080` from another device needs HTTPS, or the browser blocks the camera.

**Uploading a photo fails.** Uploads are downscaled in the browser before they are sent; if a
very large file still fails, the server's upload limit is the cause
(`DATA_UPLOAD_MAX_MEMORY_SIZE`, 12 MB).

**The first build is slow.** The InsightFace model is baked into the image on purpose, so a
request never waits on a download.

## Limitations

- **Liveness is off by default.** A printed photo can fool the kiosk. The head-turn check is
  a speed bump, not a security product.
- **One owner login**, from the environment, with no rate limiting and no second factor.
- **One camera, one site.** Multi-site needs a site column on the records.
- **One replica of `web` and `face-service`.** The web container migrates on start, so
  scaling out means moving the migration into a Job first.

The [root README](../README.md) has the deployment, the pipeline and the monitoring, and the
same limitations from the cluster's side.
