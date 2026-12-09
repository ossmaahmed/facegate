"""Embedding backends.

insightface (default): real buffalo_l model on CPU.
stub: deterministic fake embeddings derived from a hash of the image bytes. Only for
      exercising the API without the model (FACE_BACKEND=stub). It does not recognise faces.
"""
import hashlib
import logging
import os

import numpy as np

from liveness import offset_from_kps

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


    def turn_measure(self, image_bytes: bytes):
        """How far the nose sits off the middle of the eye line, from the five keypoints.

        Positive means the person turned to their own right. None when no face is found.
        """
        import cv2

        arr = np.frombuffer(image_bytes, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return None
        faces = self.app.get(img)
        if not faces:
            return None
        face = max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))
        return offset_from_kps(face.kps)


class StubBackend:
    name = "stub"

    def embed(self, image_bytes: bytes):
        if not image_bytes:
            return None
        seed = int.from_bytes(hashlib.sha256(image_bytes).digest()[:8], "big")
        emb = np.random.default_rng(seed).standard_normal(512).astype(np.float32)
        return emb / np.linalg.norm(emb)

    def turn_measure(self, image_bytes: bytes):
        # The stub has no model, so it cannot see a face and cannot see a turn either.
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
