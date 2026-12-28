# Example OCI image function implementing Rime's HTTP contract.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY server.py /app/server.py
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin app \
    && chown -R app:app /app

USER 10001:10001
EXPOSE 8080
CMD ["python", "/app/server.py"]
