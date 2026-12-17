# The HTTPS front door

The kiosk needs HTTPS: a browser only hands out the camera on a secure origin, and the ALB
has no certificate. This Worker is that HTTPS layer. It answers on
`https://<worker>.<account>.workers.dev`, terminates TLS there, and proxies every request to
the ALB, which speaks plain HTTP to the gateway Service. Nothing runs in the cluster for it:
the ALB, the Ingress and the gateway are unchanged.

```
browser --https--> <worker>.workers.dev --http--> ALB --http--> gateway --http--> web
```

`worker.js` in this folder is the copy of record. Cloudflare runs the code pasted into the
dashboard, not this file, so a change goes in both places: edit `worker.js` here, then paste
the same code into the dashboard and Deploy.

## Setup, once

1. A free Cloudflare account. No domain is needed.
2. Workers & Pages, Create, Worker. Name it `facegate`. Deploy.
3. Edit code, replace the hello-world template with `worker.js`, Deploy.
4. Turn on the `workers.dev` route for the worker, and pick the account's `workers.dev`
   subdomain if it has none yet. The name is then
   `https://facegate.<subdomain>.workers.dev`, and it stays the same for as long as the
   worker and the subdomain keep their names. That part of the dashboard moves its labels
   around, so look for `workers.dev` under the worker's Domains and Routes.
5. Put that exact hostname in `CSRF_TRUSTED_ORIGINS` in `k8s/web/configmap.yaml`, one line in
   the existing `data` block (the file indents with one space):

```yaml
 CSRF_TRUSTED_ORIGINS: "https://facegate.<subdomain>.workers.dev"
```

   Then restart the pod, because a ConfigMap change does not restart anything by itself:

```bash
kubectl -n facegate rollout restart deploy/web
```

Without that line every POST comes back 403: owner login, check-in, enroll, fix a punch.
Django compares the browser's `Origin` against `https://` plus the Host it sees, and the Host
it sees is the ALB hostname. The Workers runtime does not allow a script to set `Host`, and
the ALB passes its own name through, so the two never match. `ALLOWED_HOSTS` is `"*"`, which
is why that part needs nothing.

## What it costs, and what it does not cover

- Free plan: 100,000 requests a day, 10 ms CPU per request, 100 MB request body. A day of
  kiosk use is far under all three. The script streams the body, so a 12 MB photo spends no
  CPU.
- The hop from Cloudflare to the ALB is plain HTTP across the public internet, so passwords
  and face photos are not encrypted on that leg. A certificate on the ALB needs a domain,
  which is the thing this Worker exists to avoid. Accept that knowingly, or buy a domain and
  put an ACM certificate on the ALB.
- The Worker caches nothing and does not know any of the app's routes. It forwards method,
  path, query, body and headers as they arrive, sets `X-Forwarded-Proto`, `X-Forwarded-Host`
  and `X-Forwarded-For`, and rewrites a `Location` that points back at the ALB hostname so a
  redirect cannot drop the browser onto plain HTTP.

## Checking it

```bash
curl.exe https://facegate.<subdomain>.workers.dev/nginx-health
```

Expect `ok`. Then open the same address on a phone with the WiFi off: the kiosk loads and the
browser offers the camera. `/admin` is the owner dashboard.

Once that works from a phone, `k8s/cloudflared/` and its NetworkPolicy have no job left and
can be deleted. Until then they are the fallback.
