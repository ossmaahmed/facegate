import requests
from django.conf import settings


class FaceServiceError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _post(path, payload):
    try:
        resp = requests.post(f"{settings.FACE_SERVICE_URL}{path}", json=payload, timeout=30)
    except requests.RequestException as exc:
        raise FaceServiceError(f"face-service unreachable: {exc}")
    if resp.status_code != 200:
        try:
            detail = resp.json().get("detail", resp.text)
        except ValueError:
            detail = resp.text
        raise FaceServiceError(str(detail), status=resp.status_code)
    return resp.json()


def verify(image_b64):
    return _post("/verify", {"image_b64": image_b64})


def liveness(frames, gap_ms=None):
    """Ask the face-service whether the burst of frames shows a blink.

    gap_ms is how far apart the frames really were: the service needs it to keep its
    "eyes held shut" limit in milliseconds when the burst gets faster.
    """
    payload = {"frames": list(frames)}
    if gap_ms:
        payload["gap_ms"] = int(gap_ms)
    return _post("/liveness", payload)


def enroll(employee_id, name, image_b64):
    return _post("/enroll", {"employee_id": employee_id, "name": name, "image_b64": image_b64})


def health(timeout=1.0):
    """True when face-service answers its own health check.

    Kept short on purpose: the dashboard asks on every refresh, and a face-service
    that is down must not hold the page for longer than the check is worth.
    """
    try:
        resp = requests.get(f"{settings.FACE_SERVICE_URL}/health", timeout=timeout)
    except requests.RequestException:
        return False
    return resp.status_code == 200
