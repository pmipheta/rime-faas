# Rime worker image: leases jobs and manages warm function containers via Docker or Kubernetes.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY pyproject.toml .
COPY src ./src
RUN pip install --no-cache-dir ".[k8s]"

ENTRYPOINT ["rime-worker"]
