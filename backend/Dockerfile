# TraceLore API: FastAPI + git. Build from the backend folder: docker build -t tracelore-api .
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY tracelore ./tracelore
RUN pip install --no-cache-dir ".[server]"

# Clones and the SQLite fallback live in /data (docker compose mounts a volume there; on Render
# it is the instance disk, rebuilt on each deploy). Run as an unprivileged user.
RUN useradd --create-home --uid 1000 tracelore && mkdir -p /data && chown tracelore /data
USER tracelore
ENV TRACELORE_DATA_DIR=/data \
    TRACELORE_CLONE_DIR=/data/clones \
    PYTHONUNBUFFERED=1 \
    PORT=8000
EXPOSE 8000

CMD ["sh", "-c", "uvicorn tracelore.api.app:app --host 0.0.0.0 --port ${PORT}"]
