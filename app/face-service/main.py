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

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("face-service")

MATCH_THRESHOLD = float(os.environ.get("MATCH_THRESHOLD", "0.45"))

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


app = FastAPI(title="FaceGate face-service", lifespan=lifespan)


class EnrollIn(BaseModel):
    employee_id: int
    name: str
    image_b64: str


class VerifyIn(BaseModel):
    image_b64: str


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


@app.get("/health")
def health():
    return {"status": "ok", "backend": state["backend"].name}


@app.post("/enroll")
def enroll(body: EnrollIn):
    data = _decode(body.image_b64)
    emb = state["backend"].embed(data)
    if emb is None:
        raise HTTPException(status_code=422, detail="no_face")
    if not db.save_embedding(body.employee_id, body.name, emb.astype(np.float32).tobytes()):
        raise HTTPException(status_code=404, detail="employee_not_found")
    EMPLOYEES_ACTIVE.set(db.count_active())
    return {"ok": True}


@app.post("/verify")
def verify(body: VerifyIn):
    data = _decode(body.image_b64)
    start = time.perf_counter()
    result = {"match": False, "employee_id": None, "name": None, "score": 0.0}
    try:
        emb = state["backend"].embed(data)
        if emb is None:
            result["reason"] = "no_face"
        else:
            rows = db.active_embeddings()
            if rows:
                matrix = np.stack([np.frombuffer(r[2], dtype=np.float32) for r in rows])
                matrix = matrix / np.linalg.norm(matrix, axis=1, keepdims=True)
                scores = matrix @ emb
                best = int(np.argmax(scores))
                result["score"] = round(float(scores[best]), 4)
                if scores[best] >= MATCH_THRESHOLD:
                    result.update(match=True, employee_id=rows[best][0], name=rows[best][1])
            else:
                result["reason"] = "no_employees"
    finally:
        VERIFY_LATENCY.observe(time.perf_counter() - start)
    VERIFY_TOTAL.labels(result="match" if result["match"] else "no_match").inc()
    return result


@app.get("/metrics")
def metrics():
    try:
        EMPLOYEES_ACTIVE.set(db.count_active())
    except Exception as exc:  # keep serving metrics even if the DB is down
        log.warning("could not refresh employees_active: %s", exc)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
