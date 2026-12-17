# A stable HTTPS name: CloudFront in front of the ALB

The kiosk needs HTTPS: a browser hands out the camera only on a secure origin, and the ALB
has no certificate. CloudFront gives one HTTPS name on its own certificate, with no domain
and no new account:

```
https://dxxxxxxxxxxxxx.cloudfront.net
```

It lives in the AWS account the cluster already runs in, and the name does not change when a
pod, a node or the whole node group is replaced. The ALB stays exactly as it is; CloudFront
is a second entry point in front of it, and the gateway is still the only pod that routes.

```
browser --https--> CloudFront --http--> ALB --http--> gateway --http--> web
```

`facegate-distribution.json` in this folder is the distribution, in full. JSON cannot hold
comments, so the choices are explained here.

## What is in the file

| Field | Value | Why |
| --- | --- | --- |
| `Origins[0].DomainName` | the ALB DNS name | the same origin the browser used before |
| `CustomOriginConfig.OriginProtocolPolicy` | `http-only` | the ALB listens on 80 only: a certificate needs a domain |
| `OriginReadTimeout` | 60 | the face service can take a few seconds; the default 30 is the thing that turns a slow scan into a 504 |
| `ViewerProtocolPolicy` | `redirect-to-https` | a request over http is sent to the https name instead |
| `AllowedMethods` | all seven | the app POSTs forms, photos and fix requests |
| `CachePolicyId` | `4135ea2d-6df8-44a3-9df3-4b5a84be39ad` | the AWS-managed **CachingDisabled** policy: nothing is cached, every request reaches the app |
| `OriginRequestPolicyId` | `b689b0a8-53d0-40ab-baf2-68738e2966ac` | the AWS-managed **AllViewerExceptHostHeader** policy: every header, cookie and query string from the viewer is forwarded except `Host` |
| `PriceClass` | `PriceClass_100` | the cheapest set of edge locations: North America and Europe |
| `ViewerCertificate` | `CloudFrontDefaultCertificate` | CloudFront's own `*.cloudfront.net` certificate, which is what makes this free and domain-free |

Both policy IDs are copied from the AWS docs, not from memory: `CachingDisabled` in
[using-managed-cache-policies](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/using-managed-cache-policies.html),
`AllViewerExceptHostHeader` in
[using-managed-origin-request-policies](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/using-managed-origin-request-policies.html).

`AllViewerExceptHostHeader` is the important one and it has a consequence. CloudFront drops
the viewer's `Host` header and puts the origin's own domain there instead, so the request
arrives at Django with `Host: k8s-facegate-...elb.amazonaws.com` while the browser's
`Origin` is the CloudFront name. That is the reason for the `CSRF_TRUSTED_ORIGINS` line
below, and it cannot be avoided by using the `AllViewer` policy instead: that one hands the
ALB a `Host` header that is not its own name, which is exactly what the managed policy exists
to prevent.

## Create it

```powershell
aws sts get-caller-identity
aws cloudfront create-distribution --distribution-config file://./cloudfront/facegate-distribution.json --query "Distribution.DomainName" --output text
```

The first command proves the CLI is pointed at the right account. The second prints the only
thing needed from it, for example `d111111abcdef8.cloudfront.net`. If the CLI complains about
the path, use the full one: `file://C:\path\to\facegate\cloudfront\facegate-distribution.json`.

`CallerReference` makes the call safe to retry only if the value is new: running it twice with
the same file returns `DistributionAlreadyExists`, which means it was created the first time.
Change the string if you ever want a second distribution.

Deployment takes 5 to 15 minutes. Until the status is `Deployed`, the name answers 403 or
502. Check it with:

```powershell
aws cloudfront list-distributions --query "DistributionList.Items[?Comment=='FaceGate ALB front door'].{Id:Id,Domain:DomainName,Status:Status}" --output table
```

## Django: one line, in k8s/web/configmap.yaml

Add to the existing `data` block (the file indents with one space):

```yaml
 CSRF_TRUSTED_ORIGINS: "https://dxxxxxxxxxxxxx.cloudfront.net"
```

Then restart the pod, because a ConfigMap change does not restart anything by itself:

```bash
kubectl -n facegate delete pod -l app=web
```

Delete the pod rather than `rollout restart` the Deployment: a restart adds an annotation
that Argo CD does not have in git, so it strips it and the Deployment rolls a second time.
Deleting the pod changes no spec, so Argo has nothing to revert.

Without that line the pages load and every POST comes back 403: owner login, check-in,
enroll, fix a punch. Django compares the browser's `Origin` against `https://` plus the Host
it sees, and the Host it sees is the ALB name, so the two never match on their own.

`ALLOWED_HOSTS` needs nothing: it is already `"*"` in the same file, which is why the ALB name
in the `Host` header is accepted.

Forwarded headers: CloudFront adds `CloudFront-Forwarded-Proto` with the viewer's protocol and
`X-Forwarded-For` with the viewer's address, and `AllViewerExceptHostHeader` forwards them.
`X-Forwarded-Proto` is not useful here, because the ALB sets it from its own listener (http)
before the request reaches the gateway, so `SECURE_PROXY_SSL_HEADER` in `settings.py` never
matches and Django does not consider the request secure. Nothing in the app depends on that.
If it ever does, the change is one line in `app/web/config/settings.py`:

```python
SECURE_PROXY_SSL_HEADER = ("HTTP_CLOUDFRONT_FORWARDED_PROTO", "https")
```

## What has to be open

Nothing new. The ALB already has an HTTP listener on port 80 (`k8s/ingress/ingress.yaml`
asks for `[{"HTTP": 80}]`), and its security group already allows the internet to reach it,
which is how the browser loads the ALB today. CloudFront connects the same way.

If that rule is ever narrowed, it can be narrowed to CloudFront instead of the world, using
the AWS-managed prefix list:

```powershell
aws ec2 describe-managed-prefix-lists --query "PrefixLists[?PrefixListName=='com.amazonaws.global.cloudfront.origin-facing'].PrefixListId" --output text
```

Add TCP 80 from that prefix list to the ALB's security group. Note that the AWS Load Balancer
Controller creates and reconciles that group, so a rule added by hand there can disappear on a
later reconcile; a rule that has to survive belongs in the controller's own configuration.

## The honest caveat

The hop from CloudFront to the ALB is plain HTTP across the public internet, so passwords and
face photos are not encrypted on that leg. A certificate on the ALB needs a domain, which is
the thing this setup avoids. Accept it knowingly, or buy a domain and put an ACM certificate
on the ALB, at which point the origin policy becomes `https-only` and the caveat goes away.

Cost: CloudFront's flat-rate plans include a $0/month Free plan per distribution (1M requests
and 100 GB of data transfer a month, no overage), and AWS documents choosing the plan in the
console when a distribution is created. A distribution created from the command line stays on
pay-as-you-go, which for one kiosk is a few cents a month. Switch it in the console if the
$0 plan is the point.

## Checking it

```powershell
curl.exe https://dxxxxxxxxxxxxx.cloudfront.net/nginx-health
```

Expect `ok`. Then open the same address on a phone with the WiFi off: the kiosk loads and the
browser offers the camera. `/admin` is the owner dashboard.

Once that works, `k8s/cloudflared/` has no job left and can be deleted. Until then it is the
fallback.

## Changing or removing it

```powershell
aws cloudfront get-distribution-config --id <ID>
```

That returns the current config and its `ETag`; `aws cloudfront update-distribution` needs
both. Removing it takes two calls: disable it with `update-distribution`, wait for
`Deployed`, then `aws cloudfront delete-distribution --id <ID> --if-match <ETag>`.
