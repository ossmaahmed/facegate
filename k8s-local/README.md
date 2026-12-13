# FaceGate on minikube

A copy of `k8s/` adjusted for a local minikube: minikube's built-in `standard` storage
class instead of the EKS one, locally built images with `imagePullPolicy: IfNotPresent`,
and the nginx ingress addon instead of the AWS ALB. `k8s/` is untouched and is what EKS
uses.

Run these from the repo root, in this order.

## 1. Start minikube with ingress

```powershell
minikube start --cpus=4 --memory=6144
minikube addons enable ingress
kubectl config use-context minikube
```

The last line matters if you have more than one kubectl context: `kubectl` uses
whichever is current, and these manifests would land on that cluster instead.

The face service alone asks for 2 GB, so a smaller node will not fit the stack.

## 2. Build the three images

```powershell
docker build -t facegate-gateway:latest app/gateway
docker build -t facegate-web:latest app/web
docker build -t facegate-face-service:latest app/face-service
```

The face-service build installs InsightFace and bakes in the buffalo_l model: the first
build is slow and the image is ~3 GB.

## 3. Load them into minikube

```powershell
minikube image load facegate-gateway:latest
minikube image load facegate-web:latest
minikube image load facegate-face-service:latest
```

`docker build` puts the images in Docker Desktop's engine, not in minikube's. The
deployments pull `IfNotPresent`, so without this step the pods sit in ImagePullBackOff.

## 4. Replace the placeholders

Both Secret files ship with `change-me`:

- `k8s-local/postgres/secret.yaml`: `POSTGRES_PASSWORD`, which postgres, web and
  face-service all read.
- `k8s-local/web/secret.yaml`: `DJANGO_SECRET_KEY` and `ADMIN_PASSWORD`, the owner login.

## 5. Apply, one folder at a time

```powershell
kubectl apply -f k8s-local/namespace/
kubectl apply -f k8s-local/postgres/
kubectl apply -f k8s-local/web/
kubectl apply -f k8s-local/face-service/
kubectl apply -f k8s-local/gateway/
kubectl apply -f k8s-local/network-policies/
kubectl apply -f k8s-local/ingress/
```

Folder by folder, in that order, and not `kubectl apply -f k8s-local/`: this folder
holds a README, and kubectl refuses a directory that contains a file it cannot parse
("error reading [k8s-local/]: recognized file extensions are [.json .yaml .yml]"). The
namespace also has to exist before anything inside it.

Then watch the pods, and give face-service a few minutes to load the model:

```powershell
kubectl get pods -n facegate -w
```

## 6. Open the app

On Windows the ingress IP lives inside Docker's network, so tunnel it. Leave this
running in its own terminal (Administrator):

```powershell
minikube tunnel
```

Then open http://127.0.0.1/ .

Without the tunnel, forward the gateway instead and open http://localhost:8080/ :

```powershell
kubectl port-forward -n facegate svc/gateway 8080:80
```

## Teardown

Delete the same folders in reverse, for the same reason:

```powershell
kubectl delete -f k8s-local/ingress/
kubectl delete -f k8s-local/network-policies/
kubectl delete -f k8s-local/gateway/
kubectl delete -f k8s-local/face-service/
kubectl delete -f k8s-local/web/
kubectl delete -f k8s-local/postgres/
kubectl delete -f k8s-local/namespace/
```

That deletes the database claim as well, so the local attendance data goes with it.
`minikube stop` keeps it.
