# Running on EKS

The manifests that run FaceGate in the `facegate` namespace on the cluster Terraform
creates: Postgres with its volume, the web app, the face service, the nginx gateway, network
policies, and one Ingress in front.

`k8s-local/` is a separate copy adjusted for minikube. It has its own README. The files here
are the ones EKS uses, and the ones the pipeline edits.

## What is in here

| Folder | Objects |
| --- | --- |
| `namespace/` | The `facegate` namespace |
| `storageclass/` | `facegate-db`, a gp3 encrypted StorageClass for EBS, `reclaimPolicy: Retain` |
| `postgres/` | ConfigMap, the shared `db-credentials` Secret, headless Service, the `postgres-data` claim, StatefulSet |
| `web/` | ConfigMap, `web-secrets`, Service, Deployment |
| `face-service/` | ConfigMap, Service, Deployment |
| `gateway/` | nginx ConfigMap for cluster DNS, Service, Deployment |
| `network-policies/` | Default deny, DNS egress, then one policy per service |
| `ingress/` | One Ingress, class `alb`, everything to the gateway Service |
| `grafana/` | The FaceGate dashboard, a ConfigMap labelled for Grafana's sidecar. It lives in the `monitoring` namespace |

## Prerequisites

1. **A reachable cluster.** `aws eks update-kubeconfig --region us-east-1 --name eks`, then
   `kubectl get nodes` shows three Ready nodes.
2. **The AWS Load Balancer Controller.** Terraform creates its IAM role but does not install
   the controller. Without it the Ingress is never served and no ALB exists. The Helm command
   is in `terraform/README.md`.
3. **The EBS CSI driver.** Installed by Terraform as the `aws-ebs-csi-driver` add-on. Without
   it the Postgres claim stays `Pending`. Check with
   `kubectl -n kube-system get pods -l app.kubernetes.io/name=aws-ebs-csi-driver`.
4. **Images in ECR.** Run the pipeline for `gateway`, `web` and `face-service` first.
5. **Real secrets.** Both Secret files ship with `change-me`:
   - `postgres/secret.yaml`: `POSTGRES_PASSWORD`, used by Postgres, web and face-service.
   - `web/secret.yaml`: `DJANGO_SECRET_KEY` and `ADMIN_PASSWORD`, the owner login.

   Replace them before applying. They are placeholders in git on purpose, and they are the
   reason the repository has no real credentials.

## Apply order

Apply one folder at a time, in this order. Do not apply `k8s/` as a directory: it holds this
README, and kubectl refuses a directory that contains a file it cannot parse.

```bash
kubectl apply -f k8s/namespace/
kubectl apply -f k8s/storageclass/
kubectl apply -f k8s/postgres/
kubectl apply -f k8s/web/
kubectl apply -f k8s/face-service/
kubectl apply -f k8s/gateway/
kubectl apply -f k8s/network-policies/
kubectl apply -f k8s/ingress/
kubectl apply -f k8s/grafana/
```

The order is what makes the dependencies work: the namespace has to exist first, the
StorageClass before the claim that names it, Postgres before the two services that connect
to it, and the Ingress last because it needs the gateway Service to exist. The network
policies go on after the pods so the default deny and its exceptions are applied in one go.

`grafana/` is last because it is not part of the app: it is a dashboard for the Grafana in the
`monitoring` namespace, and that namespace has to exist first (`monitoring/README.md`). Under
Argo CD the same order matters once: if the sync runs before the chart is installed, the
ConfigMap has nowhere to go and the Application reports an error until it does.

Then watch, and give the face service a few minutes: it loads the InsightFace model before
`/health` answers 200.

```bash
kubectl get pods -n facegate -w
```

## How the image tags get in

Each Deployment names its image once, on one line:

```
image: <registry>/app:<service>-<version>
```

The pipeline is what changes it. `updateManifests` rewrites that line to the image it just
pushed, and `pushManifests` commits the file to `main`. So the registry, account and version
come from the build, and nobody edits the manifest by hand. The values committed today come
from the author's own account; the first pipeline run replaces them with yours.

Argo CD applies the committed manifests. A manual `kubectl apply` also works, and is what
you do before Argo CD is set up.

## How to reach the app

```bash
kubectl get ingress -n facegate
```

Wait for the `ADDRESS` column. The first ALB takes about three minutes. Then open
`http://<address>/`, which redirects to the kiosk. `/admin` is the owner dashboard.

It is HTTP only. The Ingress listens on port 80 and has no certificate, so the browser will
not allow the camera on that address from another machine.

The kiosk is opened on the CloudFront name instead, `https://d2anbglzao4owx.cloudfront.net`,
which serves the same gateway over HTTPS on CloudFront's own certificate. The distribution
and the one Django setting that goes with it are in `cloudfront/README.md`.

To test without the load balancer, forward the gateway:

```bash
kubectl port-forward -n facegate svc/gateway 8080:80
```

## How to verify it worked

```bash
# Every pod is Running and Ready.
kubectl get pods -n facegate

# The claim bound and a volume was provisioned.
kubectl get pvc -n facegate

# The Ingress got an address from the controller.
kubectl get ingress -n facegate

# The gateway answers its own health endpoint through the ALB.
curl -s "http://$(kubectl get ingress -n facegate -o jsonpath='{.items[0].status.loadBalancer.ingress[0].hostname}')/nginx-health"

# The app answers.
curl -s -o /dev/null -w '%{http_code}\n' "http://$(kubectl get ingress -n facegate -o jsonpath='{.items[0].status.loadBalancer.ingress[0].hostname}')/"
```

Expect `ok` from the health endpoint and `200` or `302` from the root. Then log in at
`/admin` with `ADMIN_USERNAME` and `ADMIN_PASSWORD` from `web/configmap.yaml` and
`web/secret.yaml`.

If pods stay `Pending`, the nodes are too small: the face service alone requests 1 Gi and
limits 2 Gi. If the ALB never appears, the controller is missing or its role annotation is
wrong; check `kubectl -n kube-system logs deployment/aws-load-balancer-controller`.

## Teardown

Delete the folders in reverse:

```bash
kubectl delete -f k8s/ingress/
kubectl delete -f k8s/network-policies/
kubectl delete -f k8s/gateway/
kubectl delete -f k8s/face-service/
kubectl delete -f k8s/web/
kubectl delete -f k8s/postgres/
kubectl delete -f k8s/storageclass/
kubectl delete -f k8s/namespace/
```

The database volume survives this on purpose: `facegate-db` is `Retain`, so deleting the
claim does not delete the EBS volume and the attendance data cannot be lost by a mistaken
`kubectl delete`. The volume keeps costing money until you delete it yourself, in EC2, by
its `kubernetes.io/created-for/pvc/name=postgres-data` tag.

After that, empty the ECR repository and run `terraform destroy`. The ALB is deleted with the
Ingress, so give the controller a minute before destroying the VPC.

## Why it is built this way

- **One way in.** The ALB sends everything to the gateway, and the gateway is the only pod
  that talks to web. The face service is never reachable from the internet, which is the same
  rule the Compose stack follows with its three networks.
- **Default deny, then exceptions.** Every pod is blocked in and out until a policy allows
  it, so a new workload cannot talk to Postgres by accident.
- **`Retain` on the database volume.** Storage that outlives a `kubectl delete` is worth more
  than storage that cleans up after itself.
- **One replica for web and face-service.** The web container runs `manage.py migrate` on
  start and two pods migrating at once collide, so the Deployment uses `Recreate` and stays
  at one. Scaling out means moving the migration into a Job first.

  osamaahmed
