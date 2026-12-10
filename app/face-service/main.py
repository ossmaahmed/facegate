import base64
import binascii
import logging
import os
import time
from contextlib import asynccontextmanager

import cv2
import numpy as np
from fastapi import FastAPI, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel

import db
from backend import load_backend
from liveness import DEFAULT_FRAME_MS, judge

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("face-service")

MATCH_THRESHOLD = float(os.environ.get("MATCH_THRESHOLD", "0.45"))
# Whether the web app is asking for head turns. This service still answers /turn either
# way; the switch lives in the web app so that off means off for the whole flow.
LIVENESS = os.environ.get("LIVENESS", "off").strip().strip('"').strip("'").lower() in (
    "on", "1", "true", "yes",
)
EMBEDDING_DIM = 512

# A scan sends a burst of frames. The match may look at this many of them, and it embeds
# the sharpest one plus its neighbours, so a single blurred frame cannot decide a scan.
MAX_VERIFY_FRAMES = int(os.environ.get("VERIFY_MAX_FRAMES", "16"))
VERIFY_FRAMES_TRIED = int(os.environ.get("VERIFY_FRAMES_TRIED", "3"))

# What an enrolment photo has to be before it is stored. The embedding it saves is the
# one every later check-in is compared against, so a frame that is too small, blurred, or
# holding a second person is refused here rather than rejected at the door for weeks.
ENROLL_MIN_FACE_PX = int(os.environ.get("ENROLL_MIN_FACE_PX", "100"))
ENROLL_MIN_DET_SCORE = float(os.environ.get("ENROLL_MIN_DET_SCORE", "0.65"))
ENROLL_MIN_SHARPNESS = float(os.environ.get("ENROLL_MIN_SHARPNESS", "0.06"))
ENROLL_SECOND_FACE_RATIO = float(os.environ.get("ENROLL_SECOND_FACE_RATIO", "0.4"))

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
    log.info(
        "backend=%s threshold=%s liveness=%s",
        state["backend"].name, MATCH_THRESHOLD, "on" if LIVENESS else "off",
    )
    yield
    state.clear()


app = FastAPI(title="FaceGate face-service", lifespan=lifespan)


class EnrollIn(BaseModel):
    employee_id: int
    name: str
    image_b64: str


class VerifyIn(BaseModel):
    # One image (older callers) or the burst a scan actually captures.
    image_b64: str | None = None
    frames: list[str] | None = None


class TurnIn(BaseModel):
    frames: list[str]
    # The direction the page asked for: "left" or "right", from the person's own view.
    direction: str
    # How far apart the burst's frames really were, in milliseconds, as the page measured
    # it. Only used for the report today.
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


def _embed_bytes(data: bytes):
    emb = state["backend"].embed(data)
    if emb is None:
        return None
    emb = np.asarray(emb, dtype=np.float32)
    norm = float(np.linalg.norm(emb))
    if norm == 0 or emb.shape != (EMBEDDING_DIM,):
        return None
    return emb / norm


def _embed(image_b64: str):
    return _embed_bytes(_decode(image_b64))


def _detail(gray) -> float:
    """How much detail a picture holds: the variance of its Laplacian, normalised.

    Always measured on the same 112 px square, and with brightness divided out, so a
    face near the camera and a face across the room, in a dim room or a bright one, are
    judged the same way. A blurred frame is what drops this number, and a blurred frame
    is what the matcher cannot read.
    """
    if gray is None:
        return 0.0
    small = cv2.resize(gray, (112, 112), interpolation=cv2.INTER_AREA).astype(np.float32)
    small = (small - small.mean()) / (small.std() + 1e-6)
    return float(cv2.Laplacian(small, cv2.CV_32F).var())


def sharpness(data: bytes) -> float:
    """Whole-frame detail, used to choose which frames of a burst are worth embedding."""
    arr = np.frombuffer(data, dtype=np.uint8)
    return _detail(cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE))


def select_frames(frames, keep=VERIFY_FRAMES_TRIED):
    """Which frames of a burst to match on: the sharpest one and its neighbours.

    The middle frame used to be the only one looked at, so a burst whose middle landed
    on a moving head was refused even when the frames either side were sharp. Ordering
    by distance from the sharpest frame keeps the spread: one either side of it.
    """
    if not frames:
        return []
    keep = max(1, min(int(keep), len(frames)))
    scores = [sharpness(frame) for frame in frames]
    sharpest = int(np.argmax(scores))
    return sorted(range(len(frames)), key=lambda i: (abs(i - sharpest), i))[:keep]


def enrolment_problem(faces) -> str:
    """Why this photo cannot be an enrolment photo, or "" when it can be.

    One clear face, big enough, sharp enough, and nobody else close to the camera.
    """
    if not faces:
        return "no_face"
    main = max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))
    height = float(main.bbox[3] - main.bbox[1])
    if height < ENROLL_MIN_FACE_PX:
        return "too_small"
    if float(getattr(main, "det_score", 1.0)) < ENROLL_MIN_DET_SCORE:
        return "unclear"
    others = [
        f for f in faces
        if f is not main and (f.bbox[3] - f.bbox[1]) >= ENROLL_SECOND_FACE_RATIO * height
    ]
    if others:
        return "many_faces"
    return ""


def _face_crop(img, bbox, size: int = 200):
    """The face itself, with a margin: what the admin should be shown as stored."""
    h, w = img.shape[:2]
    x1, y1, x2, y2 = [float(v) for v in bbox]
    fw, fh = x2 - x1, y2 - y1
    left = int(max(0, x1 - fw * 0.28))
    top = int(max(0, y1 - fh * 0.38))
    right = int(min(w, x2 + fw * 0.28))
    bottom = int(min(h, y2 + fh * 0.38))
    if right <= left or bottom <= top:
        return None
    crop = img[top:bottom, left:right]
    side = max(crop.shape[0], crop.shape[1])
    square = np.full((side, side, 3), 32, np.uint8)
    y = (side - crop.shape[0]) // 2
    x = (side - crop.shape[1]) // 2
    square[y:y + crop.shape[0], x:x + crop.shape[1]] = crop
    return cv2.resize(square, (size, size), interpolation=cv2.INTER_AREA)


def _crop_b64(img, bbox) -> str:
    crop = _face_crop(img, bbox)
    if crop is None:
        return ""
    ok, buf = cv2.imencode(".jpg", crop, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
    if not ok:
        return ""
    return base64.b64encode(buf.tobytes()).decode("ascii")


def best_match(frames, picked, embed, matrix):
    """(score, row index, frame index) for the best of the frames worth trying.

    An impostor still has to reach the threshold on its best frame; trying a few frames
    only stops a sharp face being thrown away because one frame of the burst blurred.
    """
    best = (0.0, None, None)
    for index in picked:
        emb = embed(frames[index])
        if emb is None:
            continue
        scores = matrix @ emb
        row = int(np.argmax(scores))
        if float(scores[row]) > best[0]:
            best = (float(scores[row]), row, index)
    return best


@app.get("/health")
def health():
    if "backend" not in state:
        return Response('{"status": "starting"}', status_code=503, media_type="application/json")
    return {"status": "ok", "backend": state["backend"].name,
            "liveness": "on" if LIVENESS else "off"}


@app.post("/enroll")
def enroll(body: EnrollIn):
    data = _decode(body.image_b64)
    faces, img = state["backend"].detect(data)
    if img is None:
        raise HTTPException(status_code=400, detail="unreadable_image")
    problem = enrolment_problem(faces)
    if problem:
        log.info("enroll refused employee=%s reason=%s faces=%s", body.employee_id, problem, len(faces))
        raise HTTPException(status_code=422, detail=problem)
    main_face = max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))
    crop = _face_crop(img, main_face.bbox)
    detail = _detail(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)) if crop is not None else 0.0
    if detail < ENROLL_MIN_SHARPNESS:
        log.info("enroll refused employee=%s reason=blurry detail=%.1f", body.employee_id, detail)
        raise HTTPException(status_code=422, detail="blurry")
    emb = _embed_bytes(data)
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
    log.info(
        "enrolled employee=%s name=%r face_px=%s detail=%.1f",
        body.employee_id, body.name, int(main_face.bbox[3] - main_face.bbox[1]), detail,
    )
    return {
        "ok": True,
        "crop_b64": _crop_b64(img, main_face.bbox),
        "face_px": int(main_face.bbox[3] - main_face.bbox[1]),
        "sharpness": round(detail, 1),
    }


@app.post("/verify")
def verify(body: VerifyIn):
    start = time.perf_counter()
    result = {"match": False, "employee_id": None, "name": None, "score": 0.0, "reason": "no_face"}
    tried = []
    try:
        encoded = list(body.frames or [])
        if not encoded and body.image_b64:
            encoded = [body.image_b64]
        if not encoded:
            raise HTTPException(status_code=400, detail="frames or image_b64 is required")
        frames = [_decode(frame) for frame in encoded[:MAX_VERIFY_FRAMES]]
        picked = select_frames(frames)
        tried = picked
        if picked:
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
                score, row, frame_index = best_match(frames, picked, _embed_bytes, matrix)
                if row is not None:
                    result["score"] = round(score, 4)
                    result["frame"] = frame_index
                    if score >= MATCH_THRESHOLD:
                        result.update(match=True, reason="match", employee_id=rows[row][0], name=rows[row][1])
                    else:
                        result["reason"] = "no_match"
                else:
                    result["reason"] = "no_face"
    finally:
        VERIFY_LATENCY.observe(time.perf_counter() - start)
    VERIFY_TOTAL.labels(result="match" if result["match"] else "no_match").inc()
    log.info(
        "verify match=%s score=%s reason=%s employee=%s frame=%s tried=%s frames=%s took=%.0fms",
        result["match"], result["score"], result["reason"], result["employee_id"],
        result.get("frame"), tried, len(encoded),
        (time.perf_counter() - start) * 1000,
    )
    return result


MAX_LIVENESS_FRAMES = int(os.environ.get("LIVENESS_MAX_FRAMES", "16"))


@app.post("/turn")
def turn(body: TurnIn):
    """Did this burst show the head turning the way the page asked?"""
    if body.direction not in ("left", "right"):
        raise HTTPException(status_code=400, detail="direction must be left or right")
    frames = body.frames[:MAX_LIVENESS_FRAMES]
    turns = []
    for frame in frames:
        try:
            turns.append(state["backend"].turn_measure(_decode(frame)))
        except HTTPException:
            turns.append(None)
    report = judge(turns, body.direction, frame_ms=body.gap_ms or DEFAULT_FRAME_MS)
    # A miss is logged loudly and with the numbers: best_turn against needed is what
    # tells a threshold that is too high from a head that turned the other way (which
    # would mean the direction is wired backwards), from a face the detector never found,
    # from a measurement that never moved (span=0, which is a code fault, not a person).
    logger = log.info if report["turn"] else log.warning
    logger(
        "turn ok=%s reason=%s dir=%s frames=%s seen=%s distinct=%s gap_ms=%s "
        "best_turn=%s needed=%s other_way=%s base=%s span=%s",
        report["turn"], report["reason"], report["direction"], report["frames"],
        report["seen"], report["distinct"], report["frame_ms"], report["best_turn"],
        report["needed"], report["other_way"], report["base"], report["span"],
    )
    return {
        **report,
        "turns": [None if value is None else round(value, 3) for value in turns],
    }


@app.get("/metrics")
def metrics():
    try:
        EMPLOYEES_ACTIVE.set(db.count_active())
    except Exception as exc:  # keep serving metrics even if the DB is down
        log.warning("could not refresh employees_active: %s", exc)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
