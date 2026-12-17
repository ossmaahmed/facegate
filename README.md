# FaceGate

Face-recognition attendance for a door, not a spreadsheet: one camera, one screen at the
entrance, and a dashboard that already knows who is in.

## 1. What FaceGate is, and the problem it solves

A small company records attendance one of three ways, and each one costs something:

- **A card or badge** is hardware to buy, hand out and replace, and it can be lent to a
  colleague on the way in. The reader is another box at the door to power and wire.
- **A fingerprint reader** is shared hardware that everybody touches, it queues at 09:00,
  and it needs its own installation and its own maintenance.
- **Paper or a spreadsheet** is free and worth nothing: the hours get argued about later,
  because "I was here at nine" is a claim, not a record.

FaceGate uses the camera that is already in a laptop or a phone and turns it into the door
terminal: a page in a browser at the entrance, nothing to install at the door, nothing to
hand out. The record is written by the system at the moment the face is recognised, with the
time, the late flag and the hours that follow from it, so nobody retypes the day afterwards.
A punch needs the face at the door rather than a card in a pocket, and with the head-turn
check on, a still photo is not enough either (the default is off: see
[Limitations](#limitations)).

**What it is.** Four services. A kiosk page that scans a face and records the punch the
person chooses, an owner dashboard with the day's attendance, a schedule, an archive and the
leave and fix requests, and an employee page with their own hours. Around the application
everything is in this repository as code: Terraform for the AWS side, Ansible for the Jenkins
box, a Jenkins pipeline that builds, scans and pushes the images, Argo CD that deploys them
from git, and Prometheus and Grafana for the metrics.

### How the pieces fit

```mermaid
flowchart LR
  browser([Browser]) -->|HTTPS| cf["CloudFront<br/>*.cloudfront.net"]
  cf -->|HTTP| alb["ALB<br/>Ingress"]
  alb --> gw["gateway<br/>nginx"]
  gw --> web["web<br/>Django 5.2 + gunicorn"]
  web --> face["face-service<br/>FastAPI + InsightFace"]
  web --> db[("Postgres 16")]
  face --> db
```

One way in. The browser never reaches the face service: the gateway proxies to `web` only,
and `web` calls `face-service` over the internal network. In the cluster the same rule is
enforced by NetworkPolicies that deny everything first and then allow one hop at a time.

`web` and `face-service` both talk to Postgres: Django owns the schema, and the face service
only reads embeddings and writes the enrolled-face column.

### What is in this repository

| Path | What is in it | Read more |
| --- | --- | --- |
| `app/` | The four services, their Dockerfiles, `docker-compose.yml`, `.env.example`, the Django tests | [app/README.md](app/README.md) |
| `terraform/` | VPC, EKS with three workers, ECR, the Jenkins EC2 instance, IAM roles for the cluster add-ons | [terraform/README.md](terraform/README.md) |
| `ansible/` | Turns the empty EC2 box into a Jenkins server: Java 21, Docker, Trivy, plugins, admin account | [ansible/README.md](ansible/README.md) |
| `jenkins/` | The shared library the pipeline calls, one file per step | [jenkins/README.md](jenkins/README.md) |
| `Jenkinsfile` | The pipeline: detect the changed services, build, scan, push, commit the new tags | [jenkins/README.md](jenkins/README.md) |
| `argocd/` | One Application object pointing at `k8s/` on `main` | [argocd/README.md](argocd/README.md) |
| `k8s/` | Everything the cluster runs: namespace, StorageClass, Postgres, web, face-service, gateway, NetworkPolicies, Ingress, the Grafana dashboard | [k8s/README.md](k8s/README.md) |
| `k8s-local/` | A copy adjusted for minikube, so the manifests can be tried without AWS | [k8s-local/README.md](k8s-local/README.md) |
| `monitoring/` | Helm values for kube-prometheus-stack, trimmed to fit three small nodes | [monitoring/README.md](monitoring/README.md) |
| `cloudfront/` | The distribution that puts a stable HTTPS name in front of the ALB | [cloudfront/README.md](cloudfront/README.md) |

## 2. The stack

Every version below is the one pinned in the repository.

| Layer | What it is | Version |
| --- | --- | --- |
| `gateway` | nginx, the only entry point; proxies to `web`, adds gzip and security headers | 1.30.9 (alpine) |
| `web` | Django and gunicorn on Python, serving the pages, the sessions and the attendance rules | Django 5.2.20, gunicorn 22.0.0, Python 3.11 |
| `face-service` | FastAPI service that turns a photo into an embedding and matches it, on CPU | FastAPI 0.168.0, InsightFace 0.7.3 with the `buffalo_l` model, onnxruntime 1.18.1, OpenCV headless 4.9.0.80 |
| `postgres` | The database: employees, attendance, schedule, leave and fix requests, audit log | Postgres 16 (alpine) |
| Infrastructure | VPC, EKS with three `t3.small` workers on Kubernetes 1.37, ECR, the Jenkins EC2 box, the IAM roles for the EBS CSI driver and the load balancer controller | Terraform 1.11 or later, AWS provider 5.x |
| Build host | Jenkins on Amazon Linux 2023 with Java 21, Docker and Trivy, configured by Ansible | Jenkins LTS, Trivy 0.77.0 |
| Pipeline | One Jenkinsfile plus a shared library; Trivy gate at `HIGH` and `CRITICAL`; images to ECR | Jenkins plugin manager 2.17.0 |
| GitOps | Argo CD applying `k8s/` from `main` on every commit, pruning and self-healing | Argo CD v3.6.6 |
| Monitoring | Prometheus, Grafana, kube-state-metrics and node-exporter for the cluster, plus the app's own metrics | kube-prometheus-stack 96.3.0 |
| Front door | CloudFront in front of the ALB, so the kiosk gets an HTTPS name the camera accepts | AWS-managed |

## 3. What you need to run it

**On your machine.** Docker Desktop, or Docker Engine with the Compose plugin. About 4 GB of
RAM free for the stack (the face service alone is limited to 2 GB), roughly 3 GB of disk for
the images and the model, port 8080 free, a webcam, and a browser that will hand out the
camera: on `localhost`, or on HTTPS. No AWS account and no cluster.

**On AWS.** An AWS account that can create VPC, EC2, IAM, EKS, ECR and CloudFront resources,
plus:

- Terraform 1.11 or later, and AWS CLI v2
- `kubectl` and Helm 3
- Ansible with the `amazon.aws` and `community.general` collections, and `boto3`
- An EC2 key pair in the region, for Ansible to reach the Jenkins box
- An S3 bucket for Terraform state
- Your own public address as a `/32`: it is the only door to Jenkins and to the Kubernetes API

The details of each are in the folder READMEs linked above.

## 4. Install and run it, in order

### On your machine

1. Clone the repository and enter the application folder.

   ```bash
   git clone https://github.com/ossmaahmed/facegate.git
   cd facegate/app
   ```

2. Create your environment file and set the owner password in it.

   ```bash
   cp .env.example .env
   ```

   `ADMIN_PASSWORD` has no working default, and `DJANGO_SECRET_KEY` should be a random value.
   The full list is in [section 5](#5-environment-variables).

3. Build and start the stack.

   ```bash
   make up          # or: docker compose up -d --build
   ```

   The first build downloads the InsightFace model (~300 MB), so it takes a few minutes.

4. Wait until every container is healthy.

   ```bash
   docker compose ps
   ```

5. Open the dashboard at <http://localhost:8080/admin> and sign in with `ADMIN_USERNAME` and
   `ADMIN_PASSWORD` from `.env`.

6. Add one employee at `/enroll` with a clear, front-facing photo, then open `/kiosk` and
   look at the camera.

`make test`, `make logs`, `make check` and `make reset` are documented in
[app/README.md](app/README.md).

### On AWS

Five stages, in this order, each in its own folder with its own README.

1. **Infrastructure.** `terraform init && terraform apply` in `terraform/`. Creates the
   network, the cluster, the registry and the Jenkins box. Takes about 15 to 20 minutes.
2. **Jenkins host.** `ansible-playbook playbooks/site.yml -e jenkins_admin_password='...'`
   in `ansible/`. Installs Docker, Trivy and Jenkins on the box Terraform made.
3. **Images.** Run the pipeline once per service in Jenkins. It puts the first tags in ECR,
   which the manifests already name.
4. **Cluster.** Install the AWS Load Balancer Controller (the Helm command is in
   [terraform/README.md](terraform/README.md): Terraform creates its IAM role but does not
   install it), then `kubectl apply -f argocd/application.yaml`. Argo CD applies `k8s/` and
   keeps it there.
5. **Monitoring and the front door.** Install the chart with `monitoring/values.yaml`, then
   create the CloudFront distribution in `cloudfront/` and add its name to
   `CSRF_TRUSTED_ORIGINS` in `k8s/web/configmap.yaml`. That is the HTTPS name the kiosk runs
   on.

### What the pipeline does after that

```mermaid
flowchart LR
  push([push to main]) --> j[Jenkins<br/>build · Trivy · push]
  j -->|commits the new image tag| git[(main)]
  git --> argo[Argo CD]
  argo --> eks[EKS · facegate namespace]
```

Jenkins works out which services the commit touched, builds only those, fails the build on
`HIGH` or `CRITICAL` vulnerabilities, pushes the images to ECR, then rewrites the image line
in `k8s/<service>/deployment.yaml` and commits it with `[skip ci]` so the pipeline does not
rebuild its own commit. CI holds no cluster credentials: its last step is a git commit, and
Argo CD takes it from there. The image tag in git is the record of what is running.

### What the monitoring shows

Prometheus pulls `/metrics` from `face-service` every 15 seconds. Three things are measured
there: `face_verify_total` by result, `face_verify_latency_seconds` as a histogram, and
`employees_active`. The cluster side comes from kube-state-metrics and node-exporter.

The FaceGate dashboard is committed as a ConfigMap in `k8s/grafana/`, so Grafana's sidecar
picks it up and it survives a cluster rebuild. Nothing in it was clicked together in the UI.
[monitoring/README.md](monitoring/README.md) explains the install, the memory budget, and the
two things that are deliberately off: Alertmanager (there is no receiver to send to) and
Prometheus persistence (6 hours in memory, no volume).

## 5. Environment variables

Every value below is an example. None of them is a real secret, and none of them belongs in
git: the app reads them from `app/.env` locally, and from the ConfigMaps and Secrets in
`k8s/` on the cluster.

| Name | What it controls | Example |
| --- | --- | --- |
| `POSTGRES_DB` | Database name | `facegate` |
| `POSTGRES_USER` | Database user | `facegate` |
| `POSTGRES_PASSWORD` | Database password | `change-me-local-db-password` |
| `POSTGRES_HOST` | Database host | `postgres` |
| `POSTGRES_PORT` | Database port | `5432` |
| `DJANGO_SECRET_KEY` | Signs sessions and form tokens. Required | `change-me-48-random-characters` |
| `DJANGO_DEBUG` | Verbose error pages; development only | `false` |
| `ALLOWED_HOSTS` | Hostnames Django answers for | `localhost,facegate.example.com` |
| `CSRF_TRUSTED_ORIGINS` | Origins allowed to post forms; must include the address you open | `http://localhost:8080,https://d111111abcdef8.cloudfront.net` |
| `ADMIN_USERNAME` | Owner login name | `admin` |
| `ADMIN_PASSWORD` | Owner login password. Required, no working default | `change-me-before-first-sign-in` |
| `TIME_ZONE` | Timezone of the working day and the late cut-off | `Africa/Cairo` |
| `WORK_START` | Shift start, local time | `09:00` |
| `LATE_GRACE_MINUTES` | Minutes after `WORK_START` before an arrival is late | `5` |
| `CHECKIN_EARLY_MINUTES` | How long before the shift a check-in is accepted | `30` |
| `MISSING_CHECKOUT_REMINDER_MINUTES` | How long after the shift ends before the employee is reminded | `10` |
| `MATCH_THRESHOLD` | Cosine similarity cut-off for a match | `0.45` |
| `LIVENESS` | Head-turn check before the punch panel opens | `off` |
| `TURN_THRESHOLD` | How far the nose must move for a turn to count | `0.5` |
| `LIVENESS_FRAMES` | Frames per burst when the head-turn check runs | `16` |
| `FACE_BACKEND` | `insightface` for the real model, `stub` for tests only | `insightface` |
| `FACE_SERVICE_URL` | Where `web` reaches the face service | `http://face-service:8001` |
| `GATEWAY_PORT` | Host port for the gateway | `8080` |
| `DATA_UPLOAD_MAX_MEMORY_SIZE` | Largest photo upload accepted, in bytes | `12582912` |
| `LOG_LEVEL` | Log verbosity | `INFO` |

## 6. How to use it, and what it does

| Surface | Who | What happens there |
| --- | --- | --- |
| Kiosk `/kiosk` | everyone at the door | Full-screen camera, scanning continuously. A recognised face shows a card with the name; the person picks the punch (check in, break start, break end, check out) and taps it. A match alone records nothing. |
| Enroll `/enroll` | owner | Add an employee with a name and one photo, from the webcam or an upload. Only the 512-dimension face embedding is stored, never the photo. |
| Dashboard `/admin` | owner | On site now, late today, absent, employees; the day log with status, first check-in, break, check-out, net hours and overtime; a picker for any past day. |
| Schedule `/schedule` | owner | Shift start and end, the break window, and off days, set per weekday. |
| Employee page `/me` | employee | One card with the next action and a running break timer, plus my week, days off and my punches. Early-leave requests start here. |
| Fix and leave requests | both | An employee asks for a punch to be corrected or a day off; the owner approves or declines; both sides keep the history. |
| Archive `/admin/archive` | owner | A deleted employee disappears from the dashboard and their attendance history stays readable. |

**How a punch is recorded.**

1. The kiosk posts a burst of frames to `/api/verify`.
2. A match returns a short-lived token that names the employee. Nothing is written yet.
3. With `LIVENESS=on`, `/api/turn` has to accept the head turn before the token is usable.
4. `/api/panel` draws the punches that are legal for that employee at that moment.
5. The person taps one, and `/api/punch` writes it with the token.

The face decides who, and the person decides what. A photo that fools the camera still cannot
choose a punch on somebody else's behalf without that token.

**The rules that make the record meaningful** are in the code, not in somebody's memory: a
scan before the check-in window opens is refused, an arrival after the shift start plus the
grace period is late, the punch panel only offers what is legal at that moment, and a
check-out nobody made is closed and flagged rather than left open.

## 7. Screenshots and the live demo

**Live:** <https://d2anbglzao4owx.cloudfront.net> — kiosk at `/kiosk`, owner dashboard at
`/admin`. It is a real deployment on EKS behind CloudFront, so the camera needs a browser
that trusts the page, and the owner login needs the password.

| | |
| --- | --- |
| <img src="docs/screenshots/admin-dashboard.png" alt="Owner dashboard over HTTPS"> | <img src="docs/screenshots/employee-page.png" alt="Employee page over HTTPS"> |
| The owner dashboard, live on the CloudFront HTTPS name: today's totals, the day log with net hours and overtime, and the activity feed, served by the pods on EKS. | The employee's own page on the same name: one card with the next action, and the shift and break window the owner set in the schedule. |

<img src="docs/screenshots/grafana.png" alt="Grafana dashboard" width="100%">

Grafana on live traffic: verifies per second by result, p95 latency, and pod restarts, CPU
and memory for the `facegate` namespace.

<img src="docs/screenshots/argocd.png" alt="Argo CD application" width="100%">

Argo CD: the `facegate` Application Healthy and Synced to `main`, applying `k8s/` on its own
after the pipeline commits.

<img src="docs/screenshots/jenkins.png" alt="Jenkins stage view" width="100%">

Jenkins build 59: the commit touched only documentation, so Detect Changes skipped build,
scan and push instead of rebuilding identical images.

## 8. How to run the tests

```bash
cd app && make test
```

331 test methods in 43 test classes cover the owner and employee logins (including the CSRF
origin regression), enrollment and its rollback, the punch rules, the late rule, leave and
fix requests, the archive, deactivated employees, the face service being down, and the
dashboard summary. The face service is mocked, so the suite needs no camera and no model.

The face service has its own tests for matching and for the head-turn check. They are plain
`unittest`, so run them inside the container that has OpenCV and the model:

```bash
docker compose exec face-service python3 -m unittest test_verify test_liveness
```

## Limitations

Said plainly, because a demo that hides them is worth less:

- **Liveness is off by default.** A printed photo can fool the kiosk. There is a head-turn
  check (`LIVENESS=on`) and it is not a security product either.
- **One owner login**, a username and password from the environment, with no rate limiting
  and no second factor.
- **One camera, one site.** Multi-site would need a site column on the records.
- **The hop from CloudFront to the ALB is plain HTTP**, so the last leg is not encrypted. A
  certificate on the ALB needs a domain, which this setup avoids on purpose.
- **One replica of `web` and `face-service`.** The web container migrates on start, so
  scaling out means moving the migration into a Job first.

## Cost

This is not free-tier. The EKS control plane and the NAT gateway come to roughly $105 a
month before any node, and the three workers, the Jenkins instance and the volumes sit on
top. `terraform destroy` is the off switch; [terraform/README.md](terraform/README.md) lists
what has to be emptied first.

## Licence

MIT — see [LICENSE](LICENSE).
