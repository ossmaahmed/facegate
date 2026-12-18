# The full image, not -slim: it is built on buildpack-deps, which already ships gcc, g++ and
# make for insightface's Cython extension, and pulls in libgomp1 through libgcc-12-dev for
# onnxruntime's OpenMP runtime. Nothing has to be installed with apt at build time, which is
# what used to hang for hours on a slow mirror.
FROM python:3.11

RUN apt-get update \
    && apt-get install --only-upgrade --no-install-recommends -y \
        libc-bin libc-dev-bin libc6 libc6-dev libunbound8 linux-libc-dev login passwd \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    MODEL_DIR=/models

WORKDIR /app

# Requirements change far less often than code, so they get their own layer: editing anything
# below never re-runs pip.
COPY requirements.txt .
# Upgrade the copies of wheel and jaraco.context bundled inside setuptools.
RUN python -m pip install --upgrade setuptools==80.10.2 \
    && python -m pip install -r requirements.txt

# Download the buffalo_l model at build time so requests never wait on a download. It sits
# above the code copy, so a code change reuses it, and it also proves at build time that the
# native libraries onnxruntime needs are present.
RUN python -c "from insightface.app import FaceAnalysis; a = FaceAnalysis(name='buffalo_l', root='/models', providers=['CPUExecutionProvider']); a.prepare(ctx_id=-1, det_size=(640, 640)); print('buffalo_l ready')"

COPY . .

RUN groupadd --system app && useradd --system --gid app --home-dir /app app \
    && chown -R app:app /app /models
USER app

EXPOSE 8001

# One worker on purpose: Prometheus counters live in process memory.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8001", "--workers", "1"]
