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


def enroll(employee_id, name, image_b64):
    return _post("/enroll", {"employee_id": employee_id, "name": name, "image_b64": image_b64})
