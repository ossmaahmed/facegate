import base64
import binascii
import logging
import os
import time
from contextlib import asynccontextmanager

import numpy as np
from fastapi import FastAPI, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel

import db
from backend import load_backend
from liveness import DEFAULT_FRAME_MS, analyse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("face-service")

MATCH_THRESHOLD = float(os.environ.get("MATCH_THRESHOLD", "0.45"))
EMBEDDING_DIM = 512

VERIFY_TOTAL = Counter("face_verify", "Verification attempts by result", ["result"])
VERIFY_LATENCY = Histogram(
    "face_verify_latency_seconds",
    "Time spent in /verify",
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10),
)
EMPLOYEES_ACTIVE = Gauge("employees_active", "Active employees with an enrolled face")
VERIFY_TOTAL.labels(result="match")
VERIFY_TOTAL.labels(result="no_match")

state = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    state["backend"] = load_backend()  # raises at startup if the model cannot load
    log.info("backend=%s threshold=%s", state["backend"].name, MATCH_THRESHOLD)
    yield
    state.clear()


app = FastAPI(title="FaceGate face-service", lifespan=lifespan)


class EnrollIn(BaseModel):
    employee_id: int
    name: str
    image_b64: str


class VerifyIn(BaseModel):
    image_b64: str


class LivenessIn(BaseModel):
    frames: list[str]
    # How far apart the burst's frames really were, in milliseconds. The page measures
    # it, encode time included, so "eyes held shut" can stay a time budget.
    gap_ms: int | None = None


def _decode(image_b64: str) -> bytes:
    if "," in image_b64[:64]:  # tolerate data URLs
        image_b64 = image_b64.split(",", 1)[1]
    try:
        data = base64.b64decode(image_b64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="image_b64 is not valid base64")
    if not data:
        raise HTTPException(status_code=400, detail="empty image")
    return data


def _embed(image_b64: str):
    emb = state["backend"].embed(_decode(image_b64))
    if emb is None:
        return None
    emb = np.asarray(emb, dtype=np.float32)
    norm = float(np.linalg.norm(emb))
    if norm == 0 or emb.shape != (EMBEDDING_DIM,):
        return None
    return emb / norm


@app.get("/health")
def health():
    if "backend" not in state:
        return Response('{"status": "starting"}', status_code=503, media_type="application/json")
    return {"status": "ok", "backend": state["backend"].name}


@app.post("/enroll")
def enroll(body: EnrollIn):
    emb = _embed(body.image_b64)
    if emb is None:
        raise HTTPException(status_code=422, detail="no_face")
    try:
        saved = db.save_embedding(body.employee_id, body.name, emb.tobytes())
    except Exception as exc:
        log.error("enroll db error for employee %s: %s", body.employee_id, exc)
        raise HTTPException(status_code=503, detail="database_unavailable")
    if not saved:
        raise HTTPException(status_code=404, detail="employee_not_found")
    try:
        EMPLOYEES_ACTIVE.set(db.count_active())
    except Exception as exc:
        log.warning("could not refresh employees_active: %s", exc)
    log.info("enrolled employee=%s name=%r", body.employee_id, body.name)
    return {"ok": True}


@app.post("/verify")
def verify(body: VerifyIn):
    start = time.perf_counter()
    result = {"match": False, "employee_id": None, "name": None, "score": 0.0, "reason": "no_face"}
    try:
        emb = _embed(body.image_b64)
        if emb is not None:
            try:
                rows = db.active_embeddings()
            except Exception as exc:
                log.error("verify db error: %s", exc)
                raise HTTPException(status_code=503, detail="database_unavailable")
            if not rows:
                result["reason"] = "no_employees"
            else:
                matrix = np.stack([np.frombuffer(r[2], dtype=np.float32) for r in rows])
                matrix = matrix / np.linalg.norm(matrix, axis=1, keepdims=True)
                scores = matrix @ emb
                best = int(np.argmax(scores))
                result["score"] = round(float(scores[best]), 4)
                if scores[best] >= MATCH_THRESHOLD:
                    result.update(match=True, reason="match", employee_id=rows[best][0], name=rows[best][1])
                else:
                    result["reason"] = "no_match"
    finally:
        VERIFY_LATENCY.observe(time.perf_counter() - start)
    VERIFY_TOTAL.labels(result="match" if result["match"] else "no_match").inc()
    log.info(
        "verify match=%s score=%s reason=%s employee=%s took=%.0fms",
        result["match"], result["score"], result["reason"], result["employee_id"],
        (time.perf_counter() - start) * 1000,
    )
    return result


MAX_LIVENESS_FRAMES = int(os.environ.get("LIVENESS_MAX_FRAMES", "16"))


@app.post("/liveness")
def liveness(body: LivenessIn):
    """Does this burst of frames contain a blink?"""
    frames = body.frames[:MAX_LIVENESS_FRAMES]
    ratios = []
    for frame in frames:
        try:
            ratios.append(state["backend"].eye_ratio(_decode(frame)))
        except HTTPException:
            ratios.append(None)
    report = analyse(ratios, frame_ms=body.gap_ms or DEFAULT_FRAME_MS)
    # A miss is logged loudly and with the numbers: best_rise against needed is what
    # tells a threshold that is too high from a room that is too dark or a face the
    # landmarks never landed on (seen low).
    logger = log.info if report["blink"] else log.warning
    logger(
        "liveness blink=%s reason=%s frames=%s seen=%s distinct=%s gap_ms=%s "
        "max_closed=%s best_rise=%s needed=%s open_ratio=%s jitter=%s",
        report["blink"], report["reason"], report["frames"], report["seen"],
        report["distinct"], report["frame_ms"], report["max_closed_frames"],
        report["best_rise"], report["needed"], report["open_ratio"], report["jitter"],
    )
    return {
        **report,
        "ratios": [None if ratio is None else round(ratio, 3) for ratio in ratios],
    }


@app.get("/metrics")
def metrics():
    try:
        EMPLOYEES_ACTIVE.set(db.count_active())
    except Exception as exc:  # keep serving metrics even if the DB is down
        log.warning("could not refresh employees_active: %s", exc)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
