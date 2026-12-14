# GitOps (Argo CD)

Argo CD runs inside the cluster and keeps it equal to what is committed in `k8s/`. The
pipeline builds, scans and pushes one image, then commits the new tag into
`k8s/<service>/deployment.yaml`; Argo CD sees that commit on `main` and rolls the service
out. CI never holds cluster credentials, and nobody applies manifests by hand.

That is the whole point of the split: `jenkins/` ends at a git commit, and `argocd/` starts
from it. The image tag in git is the record of what is deployed.

The repository is public, so Argo CD reads it over HTTPS with no repository credentials.
Nothing secret goes into Argo CD's configuration.

## Layout

```
argocd/application.yaml   the Application that points at k8s/ on main
```

One object. Everything the cluster runs is a manifest under `k8s/`, and this Application
watches that folder. Argo CD does not manage itself from this repository.

## Prerequisites

1. **A reachable cluster.** `kubectl get nodes` shows three Ready nodes, the same check as
   `k8s/README.md`. Argo CD installs into the cluster it is pointed at.
2. **The AWS Load Balancer Controller.** Argo CD creates the Ingress from `k8s/ingress/`,
   but only the controller turns it into an ALB. Its install command is in
   `terraform/README.md`.
3. **Images in ECR.** Run the pipeline once for `gateway`, `web` and `face-service`, so the
   tags already committed in `k8s/` resolve.
4. **Real values for the two Secrets.** `k8s/postgres/secret.yaml` and
   `k8s/web/secret.yaml` ship `change-me`, and that placeholder stays in git: the repository
   is public, so real credentials are never committed. You set them in the cluster, and
   Argo CD is configured to leave them alone.

## Install

Pin the version. `stable` moves under you and an unattended upgrade of the thing that
deploys everything else is not worth it. This is `v3.6.6`, the current release.

```bash
kubectl create namespace argocd
kubectl apply -n argocd --server-side --force-conflicts \
  -f https://raw.githubusercontent.com/argoproj/argo-cd/v3.6.6/manifests/install.yaml
```

`--server-side --force-conflicts` is what the upstream instructions use: the CRDs are too
large for a client-side apply, and the flag lets a re-run take ownership of fields an
earlier apply left behind.

Then wait for the components:

```bash
kubectl -n argocd get pods
```

## The admin password

The server generates it on first start:

```bash
kubectl -n argocd get secret argocd-initial-admin-secret \
  -o jsonpath='{.data.password}' | base64 -d
```

The user is `admin`. Change it with `argocd account update-password` and then delete that
Secret.

The UI, over a port-forward:

```bash
kubectl -n argocd port-forward svc/argocd-server 8080:443
```

Open https://localhost:8080 and accept the self-signed certificate. The CLI uses the same
forward:

```bash
argocd login localhost:8080 --username admin --insecure
```

## Register the Application

One command, once:

```bash
kubectl apply -f argocd/application.yaml
```

Argo CD reads `k8s/` on `main` and creates everything in it. The folder also holds a
README, which Argo CD ignores: it only reads `.yaml` and `.json`.

## Then the Secrets, which Argo CD does not manage

The Application ignores `/data` on Secrets, and `RespectIgnoreDifferences=true` makes that
hold during a sync and not only in the diff. So Argo CD creates the two Secrets once, with
the committed placeholder, and then leaves them alone: real values patched into the cluster
are safe, and `selfHeal` never puts `change-me` back.

Patch them:

```bash
kubectl -n facegate create secret generic db-credentials \
  --from-literal=POSTGRES_PASSWORD='<database password>' \
  --dry-run=client -o yaml | kubectl apply -f -

kubectl -n facegate create secret generic web-secrets \
  --from-literal=DJANGO_SECRET_KEY='<long random string>' \
  --from-literal=ADMIN_PASSWORD='<owner login password>' \
  --dry-run=client -o yaml | kubectl apply -f -
```

**These values never go into git.** The two files in `k8s/` keep the placeholder on
purpose; that is the only version that is committed.

The pods read the Secrets as environment variables, so restart the two that changed:

```bash
kubectl -n facegate rollout restart deployment/web deployment/face-service
```

Postgres is the one to get right. It sets its superuser password once, when it initialises
an empty volume, and patching the Secret afterwards does not change the password inside the
database. If it already started with the placeholder, set it in the database too:

```bash
kubectl -n facegate exec -i postgres-0 -- psql -U facegate -d facegate -c \
  "ALTER USER facegate WITH PASSWORD '<the same database password>'"
```

The simpler path on a fresh cluster is to create the two Secrets before you apply the
Application: Postgres then initialises with the real password and nothing has to be
changed after the fact.

## How to verify it worked

```bash
kubectl -n argocd get application facegate
kubectl -n facegate get pods
```

`SYNC STATUS` turns `Synced` and `HEALTH STATUS` `Healthy` within a minute or two. Give the
face service longer than the rest: it loads the InsightFace model before `/health` answers,
so it stays `Progressing` for a few minutes. In the UI the same state shows as a green card
with every resource healthy.

If the Application says `Synced` while the `facegate` namespace is still empty, check
`directory.recurse` in the source: `k8s/` is one folder per service, and a non-recursive
read finds no manifests and still reports `Synced`.

## Once Argo CD owns these resources

- **Stop running `kubectl apply -f k8s/...`.** The Application is the writer now. A manual
  apply is not fatal, but the two disagree and `selfHeal` reverts the manual change at the
  next comparison. The Secrets are the exception: their data is yours to set.
- **`prune: true` deletes.** A manifest removed from `k8s/` is deleted from the cluster on
  the next sync, together with the objects it created. Removing the Postgres StatefulSet
  does not lose the data, because `facegate-db` is `Retain`, but the claim and Service go
  with it.
- **A commit to `main` reaches the cluster.** The Trivy scan still gates the image, but
  there is no staging step: what lands on `main` is what runs.

## Resources

Argo CD's components want roughly 1 to 2 GB of memory together: `argocd-server`,
`argocd-repo-server`, `argocd-application-controller`, `argocd-redis`, plus
`argocd-dex-server`, `argocd-applicationset-controller` and
`argocd-notifications-controller`, which this setup does not use.

The node group is three `t3.small` instances, 2 GB each, and the face service alone
requests 1 Gi, so the cluster is close to full before Argo CD is added. If pods stay
`Pending` after the install, either raise the node group in `terraform/models/eks` or scale
the unused components to zero:

```bash
kubectl -n argocd scale deployment/argocd-dex-server \
  deployment/argocd-applicationset-controller \
  deployment/argocd-notifications-controller --replicas=0
```

Login is local `admin` here, not SSO, which is why `dex` is not needed.
