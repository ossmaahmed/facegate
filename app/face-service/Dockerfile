FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    MODEL_DIR=/models

# A stalled connection to the Debian mirror can leave apt waiting for hours. Cap every
# connection, retry a few times, and let the build fail instead of hanging.
RUN printf '%s\n' \
      'Acquire::http::Timeout "20";' \
      'Acquire::https::Timeout "20";' \
      'Acquire::Retries "3";' \
      'Acquire::http::Pipeline-Depth "0";' \
      > /etc/apt/apt.conf.d/99-network-timeouts

ENV DEBIAN_FRONTEND=noninteractive

# insightface compiles a small Cython extension, so build tools are needed while installing.
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt \
    && apt-get purge -y build-essential && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

# Download the buffalo_l model at build time so requests never wait on a download.
RUN python -c "from insightface.app import FaceAnalysis; a = FaceAnalysis(name='buffalo_l', root='/models', providers=['CPUExecutionProvider']); a.prepare(ctx_id=-1, det_size=(640, 640)); print('buffalo_l ready')"

COPY . .

RUN groupadd --system app && useradd --system --gid app --home-dir /app app \
    && chown -R app:app /app /models
USER app

EXPOSE 8001

# One worker on purpose: Prometheus counters live in process memory.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8001", "--workers", "1"]
