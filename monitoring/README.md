# Monitoring

Prometheus and Grafana for the cluster, installed with the `kube-prometheus-stack` chart and
the trimmed values in `values.yaml`.

These are Helm values, not Kubernetes manifests, so they are not under `k8s/`: Argo CD syncs
`k8s/` and would try to apply a values file as an object. The chart is installed by hand, in
its own `monitoring` namespace.

## What the stack does

Prometheus pulls, nothing pushes. Anything that wants to be measured serves `/metrics`, plain
text lines of numbers. Prometheus calls it every 15 seconds, stores the numbers with their
timestamps and answers queries over them. Because it pulls, a dead target stops answering
instead of quietly stopping its reports.

Grafana measures nothing. It queries Prometheus and draws the result, so an empty panel is a
question about Prometheus, not about Grafana.

The chart adds what makes this useful on a cluster: node-exporter for the CPU, memory and disk
of each node, kube-state-metrics for pod restarts and replica counts, the operator that turns
ServiceMonitor objects into scrape config, and the dashboards. `face-service` already serves
counters and a histogram at `/metrics`, so nothing in `app/` had to change.

## What it costs

| Component | Requests | Limits |
| --- | --- | --- |
| Prometheus | 250Mi | 800Mi |
| Grafana | 100Mi | 250Mi |
| kube-state-metrics | 50Mi | 150Mi |
| node-exporter, 3 nodes | 90Mi | 300Mi |
| operator | 50Mi | 200Mi |
| **Total** | **540Mi** | **1.66Gi** |

540Mi of requests, under the 900Mi this stage is allowed to take. The three t3.small nodes had
about 1.7 GiB of requests free, and the chart at its defaults asks for more than that: the
Prometheus request alone is 1Gi, and Alertmanager is a pod nothing would read. So every
component is cut down, Alertmanager is off, and the four control-plane jobs are off because
EKS does not expose those endpoints to a scrape. Limits sit above requests on purpose: a
request is what the scheduler reserves, a limit is what a burst may use.

Retention is 6 hours with no volume, so the data is lost when Prometheus restarts. A
`volumeClaimTemplate` of 10Gi gp3 (about $0.80 a month) is the upgrade when the history needs
to survive.

## Before the install

The Grafana password is a Secret in the cluster, made before the chart goes in, so no password
is ever in git. Pick one and keep it in your password manager.

```bash
kubectl create namespace monitoring

kubectl -n monitoring create secret generic grafana-admin \
  --from-literal=admin-user=admin \
  --from-literal=admin-password='choose-a-password'
```

The chart reads the keys `admin-user` and `admin-password`, and the values file points Grafana
at this Secret by name. Without it Grafana never becomes ready.

## Install

From the repository root:

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update prometheus-community
helm install monitoring prometheus-community/kube-prometheus-stack \
  --namespace monitoring \
  --version 96.3.0 \
  -f monitoring/values.yaml
```

`--version` is pinned so the values keep matching the chart. Upgrading is a separate decision,
made by reading that release's notes.

## Open Grafana

```bash
kubectl -n monitoring port-forward svc/monitoring-grafana 3000:80
```

Then http://localhost:3000, `admin` and the password from the Secret. The dashboards are under
General, and `FaceGate - Overview` is the one this repository owns. Port-forward is not
reachable from the internet, which is what you want while the login is one password.

## Verify it worked

```bash
# Seven pods, all Running: operator, grafana, kube-state-metrics, one Prometheus,
# and one node-exporter on each of the three nodes.
kubectl -n monitoring get pods

# Prometheus reports itself ready.
kubectl -n monitoring get prometheus
```

Then check the scraping itself:

```bash
kubectl -n monitoring port-forward svc/monitoring-kube-prometheus-prometheus 9090:9090
```

Open http://localhost:9090/targets. The targets under `serviceMonitor/monitoring/...` should be
`UP`, and the `face-service` job should be listed with the one target from `values.yaml`. In
the query box `face_verify_total` returns two series, one per result label, once somebody has
used the kiosk.

The FaceGate dashboard is committed with the app, in
`k8s/grafana/facegate-dashboard.yaml`, and Argo CD applies it. It carries the
`grafana_dashboard: "1"` label, so the sidecar that runs next to Grafana picks it up from
the `monitoring` namespace and reloads without a restart. Nothing to click in the UI, and it
survives a rebuild of the cluster.

The three queries it draws:

```promql
# verifies per second, split by match and no_match
sum by (result) (rate(face_verify_total[5m]))

# how slow /verify is, 95th percentile
histogram_quantile(0.95, sum by (le) (rate(face_verify_latency_seconds_bucket[5m])))

# enrolled employees, refreshed on every scrape of face-service
employees_active
```

## One thing outside this folder

`k8s/network-policies/face-service.yaml` lets only the `web` pods reach port 8001, and a
NetworkPolicy counts traffic from every namespace. Prometheus in `monitoring` is blocked until
it is allowed in. NetworkPolicies add up, so the fix is a second policy, not an edit:

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-prometheus
  namespace: facegate
spec:
  podSelector: {matchLabels: {app: face-service}}
  policyTypes: [Ingress]
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: monitoring
      ports: [{protocol: TCP, port: 8001}]
```

Until it is applied, the `face-service` target shows as down and only the cluster metrics are
there.

## Remove

```bash
helm uninstall monitoring -n monitoring
kubectl delete namespace monitoring
```

`helm uninstall` leaves the chart's CRDs behind, which is normal and harmless. To remove them
too, after the uninstall:

```bash
kubectl get crd -o name | grep monitoring.coreos.com | xargs -r kubectl delete
```
