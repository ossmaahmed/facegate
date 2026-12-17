// FaceGate front door: one stable HTTPS name in front of the ALB.
//
// Why this exists: the kiosk camera needs HTTPS. A browser only hands out a camera on a
// secure origin, and the ALB has no certificate (a certificate needs a domain). This
// Worker is the HTTPS layer: it answers on <name>.<account>.workers.dev, terminates TLS
// there, and proxies every request to the ALB over plain HTTP. Nothing runs in the cluster
// for it, and the ALB, the Ingress and the gateway are unchanged.
//
// What it forwards: method, path, query string, request body (streamed, never buffered, so
// a 12 MB photo does not touch the Worker's 10 ms CPU budget) and every request header.
//
// What it adds: X-Forwarded-For with the real client IP, X-Forwarded-Host with the name the
// browser used, and X-Forwarded-Proto: https.
//
// The one thing it cannot do: the Workers runtime does not let a script set the Host
// header, so the ALB receives Host: <alb hostname>. Django's ALLOWED_HOSTS is "*", so that
// is accepted, but it means Django sees a Host that does not match the browser's Origin.
// That is why CSRF_TRUSTED_ORIGINS in k8s/web/configmap.yaml has to list this Worker's
// hostname, or every POST (login, check-in, enroll) comes back 403.

const UPSTREAM =
  "http://k8s-facegate-facegate-376f189150-2005448610.us-east-1.elb.amazonaws.com";

export default {
  async fetch(request) {
    const incoming = new URL(request.url);
    const target = new URL(incoming.pathname + incoming.search, UPSTREAM);

    const headers = new Headers(request.headers);
    headers.set("X-Forwarded-Proto", "https");
    headers.set("X-Forwarded-Host", incoming.host);
    const clientIp = request.headers.get("CF-Connecting-IP");
    if (clientIp) headers.set("X-Forwarded-For", clientIp);

    const init = { method: request.method, headers, redirect: "manual" };
    // A body on GET or HEAD makes fetch() throw.
    if (request.method !== "GET" && request.method !== "HEAD") {
      init.body = request.body;
    }

    let upstream;
    try {
      upstream = await fetch(target, init);
    } catch (err) {
      return new Response(`FaceGate: the ALB did not answer (${err.message})\n`, {
        status: 502,
        headers: { "Content-Type": "text/plain; charset=utf-8" },
      });
    }

    // redirect: "manual" above, so a 3xx comes back here untouched. If its Location points
    // at the ALB hostname, the browser would leave this HTTPS name and drop to plain HTTP,
    // so that case is rewritten onto this hostname. Django's own redirects are relative,
    // which is why this is a safety net and not the normal path.
    const responseHeaders = new Headers(upstream.headers);
    const location = responseHeaders.get("Location");
    if (location && location.includes(new URL(UPSTREAM).host)) {
      responseHeaders.set("Location", location.replace(/^https?:\/\/[^/]+/, incoming.origin));
    }

    return new Response(upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: responseHeaders,
    });
  },
};
