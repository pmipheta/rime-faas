# Python function runtime used by Rime code functions.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    RIME_FUNCTION_DIR=/app/function

RUN pip install --no-cache-dir "fastapi>=0.115,<1.0" "uvicorn>=0.30,<1.0" \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin app \
    && mkdir -p /app/function /state /tmp \
    && chown -R app:app /app /state

WORKDIR /app
COPY src/rime_faas/function_server.py /app/server.py

USER 10001:10001
EXPOSE 8080
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8080", "--log-level", "warning", "--no-access-log"]
