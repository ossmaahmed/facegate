# FaceGate

Face-recognition attendance for a door, not a spreadsheet. An employee walks up to the kiosk
screen, the camera recognises the face, they tap the punch they want, and the record lands in
Postgres with its time, its late flag and the hours that follow from it.

**Live:** <https://d2anbglzao4owx.cloudfront.net> — kiosk at `/kiosk`, owner dashboard at `/admin`

The application is four services. Everything around it is in this repository as code:
Terraform for the AWS side, Ansible for the Jenkins box, a Jenkins pipeline that builds,
scans and pushes the images, Argo CD that deploys them from git, and Prometheus and Grafana
for the metrics.

## Screenshots

| | |
| --- | --- |
| <img src="docs/screenshots/admin-dashboard.png" alt="Owner dashboard over HTTPS"> | <img src="docs/screenshots/employee-page.png" alt="Employee page over HTTPS"> |
| The owner dashboard, live on the CloudFront HTTPS name: today's totals, the day log with net hours and overtime, and the activity feed, served by the pods on EKS. | The employee's own page on the same name: one card with the next action, and the shift and break window the owner set in the schedule. |

<img src="docs/screenshots/grafana.png" alt="Grafana dashboard" width="100%">

Grafana on live traffic: verifies per second by result, p95 latency, and pod restarts, CPU and memory for the `facegate` namespace.

<img src="docs/screenshots/argocd.png" alt="Argo CD application" width="100%">

Argo CD: the `facegate` Application Healthy and Synced to `main`, applying `k8s/` on its own after the pipeline commits.

<img src="docs/screenshots/jenkins.png" alt="Jenkins stage view" width="100%">

Jenkins build 59: the commit touched only documentation, so Detect Changes skipped build, scan and push instead of rebuilding identical images.

## What it does

| Surface | Who | What happens there |
| --- | --- | --- |
| Kiosk `/kiosk` | everyone at the door | Full-screen camera, scanning continuously. A recognised face shows a card with the name; the person picks the punch (check in, break start, break end, check out) and taps it. A match alone records nothing. |
| Enroll `/enroll` | owner | Add an employee with a name and one photo, from the webcam or an upload. Only the 512-dimension face embedding is stored, never the photo. |
| Dashboard `/admin` | owner | On site now, late today, absent, employees; the day log with status, first check-in, break, check-out, net hours and overtime; a picker for any past day. |
| Schedule `/schedule` | owner | Shift start and end, the break window, and off days, set per weekday. |
| Employee page `/me` | employee | One card with the next action and a running break timer, plus my week, days off and my punches. Early-leave requests start here. |
| Fix and leave requests | both | An employee asks for a punch to be corrected or a day off; the owner approves or declines; both sides keep the history. |
| Archive `/admin/archive` | owner | A deleted employee disappears from the dashboard and their attendance history stays readable. |

The rules that make the record meaningful are in the app, not in a person's memory: a scan
before the check-in window opens is refused, an arrival after the shift start plus the grace
period is late, the kiosk only offers the punches that are legal at that moment, and a
check-out nobody made is closed and flagged rather than left open.

## Architecture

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

| Service | Stack | Port | Job |
| --- | --- | --- | --- |
| `gateway` | nginx 1.30 (alpine) | 80 | The only entry point: proxies to `web`, adds gzip and security headers, and answers `/nginx-health` for the load balancer |
| `web` | Django 5.2, gunicorn 22, Python 3.11 | 8000 | Pages, sessions, attendance rules, the database schema |
| `face-service` | FastAPI, InsightFace `buffalo_l` on CPU, onnxruntime | 8001 | Turns a photo into an embedding and matches it; serves `/metrics` |
| `postgres` | Postgres 16 (alpine) | 5432 | Employees, attendance, schedule, leave and fix requests, audit log |

`web` and `face-service` both talk to Postgres: Django owns the schema, and the face service
only reads embeddings and updates the enrolled-face column.

## Repository layout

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

## Run it locally

Requires Docker with the Compose plugin. No AWS account, no cluster.

```bash
git clone https://github.com/ossmaahmed/facegate.git
cd facegate/app
cp .env.example .env        # set ADMIN_PASSWORD at least
docker compose up -d --build
```

Then <http://localhost:8080/> is the kiosk and `/admin` is the owner dashboard, with the
credentials from `.env`. The first build downloads the InsightFace model (~300 MB), so give
it a few minutes. Everything else, including the environment variables and the dev-mode
override, is in [app/README.md](app/README.md).

## Deploy on AWS

Five stages, each in its own folder with its own README. The order matters.

| # | Stage | Command | Why it comes here |
| --- | --- | --- | --- |
| 1 | Infrastructure | `terraform apply` in `terraform/` | Creates the network, the cluster, the registry and the Jenkins box |
| 2 | Jenkins host | `ansible-playbook playbooks/site.yml` in `ansible/` | Installs Docker, Trivy and Jenkins on the box Terraform made |
| 3 | Images | the pipeline in Jenkins, once per service | Puts the first tags in ECR, which the manifests already name |
| 4 | Cluster | `kubectl apply -f argocd/application.yaml` | Argo CD then applies `k8s/` and keeps it there |
| 5 | Monitoring and front door | Helm chart, then the CloudFront distribution | Metrics for the pods, and an HTTPS name the camera will accept |

The AWS Load Balancer Controller is the one piece Terraform does not install: it creates the
IAM role, and the Helm command is in [terraform/README.md](terraform/README.md). Without it
the Ingress exists and no ALB does.

## CI/CD

```mermaid
flowchart LR
  push([push to main]) --> j[Jenkins<br/>build · Trivy · push]
  j -->|commits the new image tag| git[(main)]
  git --> argo[Argo CD]
  argo --> eks[EKS · facegate namespace]
```

Jenkins works out which services the commit touched, builds only those, fails the build on
`HIGH` or `CRITICAL` vulnerabilities, pushes the images to ECR, and then rewrites the image
line in `k8s/<service>/deployment.yaml` and commits it with `[skip ci]` so the pipeline does
not rebuild its own commit. CI holds no cluster credentials: its last step is a git commit,
and Argo CD takes it from there. The image tag in git is the record of what is running.

## Monitoring

Prometheus pulls `/metrics` from `face-service` every 15 seconds. Three things are measured
there: `face_verify_total` by result, `face_verify_latency_seconds` as a histogram, and
`employees_active`. The cluster side comes from kube-state-metrics and node-exporter.

The FaceGate dashboard is committed as a ConfigMap in `k8s/grafana/`, so Grafana's sidecar
picks it up and it survives a cluster rebuild. Nothing in it was clicked together in the UI.
[monitoring/README.md](monitoring/README.md) explains what is installed, the memory budget
and the two things that are deliberately off: Alertmanager (no receiver to send to) and
Prometheus persistence (6 hours in memory, no volume).

## Tests

```bash
cd app && make test
```

The Django suite covers the owner and employee logins, enrollment, the punch rules, the
late rule, leave and fix requests, the archive, and the dashboard summary, with the face
service mocked so no camera or model is needed. The face service has its own tests
for matching and for the head-turn check.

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

## License

MIT — see [LICENSE](LICENSE).
