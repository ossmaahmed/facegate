"""Embedding backends.

insightface (default): real buffalo_l model on CPU.
stub: deterministic fake embeddings derived from a hash of the image bytes. Only for
      exercising the API without the model (FACE_BACKEND=stub). It does not recognise faces.
"""
import hashlib
import logging
import os

import numpy as np

from liveness import eye_ratio

log = logging.getLogger("face-service")


class InsightFaceBackend:
    name = "insightface"

    def __init__(self):
        import cv2  # noqa: F401
        from insightface.app import FaceAnalysis

        root = os.environ.get("MODEL_DIR", "/models")
        self.app = FaceAnalysis(name="buffalo_l", root=root, providers=["CPUExecutionProvider"])
        self.app.prepare(ctx_id=-1, det_size=(640, 640))

    def embed(self, image_bytes: bytes):
        import cv2

        arr = np.frombuffer(image_bytes, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return None
        faces = self.app.get(img)
        if not faces:
            return None
        face = max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))
        emb = np.asarray(face.normed_embedding, dtype=np.float32)
        return emb / np.linalg.norm(emb)


    def eye_ratio(self, image_bytes: bytes):
        """Eyes-to-skin brightness ratio for one frame, or None when no face is found."""
        import cv2

        arr = np.frombuffer(image_bytes, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return None
        faces = self.app.get(img)
        if not faces:
            return None
        face = max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))
        left, right = face.kps[0], face.kps[1]
        gap = float(np.linalg.norm(np.asarray(right, dtype=np.float64) - np.asarray(left, dtype=np.float64)))
        if gap <= 0:
            return None
        half = max(2, int(gap * 0.18))

        def box_mean(cx, cy, height):
            x0 = max(0, int(cx - half))
            x1 = min(img.shape[1], int(cx + half))
            y0 = max(0, int(cy - height))
            y1 = min(img.shape[0], int(cy + height))
            if x1 <= x0 or y1 <= y0:
                return None
            patch = img[y0:y1, x0:x1]
            if patch.size == 0:
                return None
            return float(patch.mean())

        eyes = [m for m in (box_mean(left[0], left[1], half), box_mean(right[0], right[1], half)) if m is not None]
        skin = [
            m for m in (
                box_mean(left[0], left[1] + gap * 0.45, half),
                box_mean(right[0], right[1] + gap * 0.45, half),
            ) if m is not None
        ]
        if not eyes or not skin:
            return None
        return eye_ratio(sum(eyes) / len(eyes), sum(skin) / len(skin))


class StubBackend:
    name = "stub"

    def embed(self, image_bytes: bytes):
        if not image_bytes:
            return None
        seed = int.from_bytes(hashlib.sha256(image_bytes).digest()[:8], "big")
        emb = np.random.default_rng(seed).standard_normal(512).astype(np.float32)
        return emb / np.linalg.norm(emb)

    def eye_ratio(self, image_bytes: bytes):
        # The stub has no model, so it cannot see a face and cannot see a blink either.
        return None


def load_backend():
    kind = os.environ.get("FACE_BACKEND", "insightface").lower()
    if kind == "stub":
        log.warning("FACE_BACKEND=stub: fake embeddings, for testing only")
        return StubBackend()
    if kind != "insightface":
        raise RuntimeError(f"Unknown FACE_BACKEND '{kind}' (use 'insightface' or 'stub')")
    try:
        return InsightFaceBackend()
    except Exception as exc:  # fail loudly at startup, never fall back silently
        raise RuntimeError(
            "Could not load the InsightFace buffalo_l model from MODEL_DIR="
            f"{os.environ.get('MODEL_DIR', '/models')}: {exc}"
        ) from exc
