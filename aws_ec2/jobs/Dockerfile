# Runtime for the former Cognite Functions. The code itself is NOT baked in: docker-compose mounts ./jobs at /app
# (read-only), so a code change is a copy + `docker compose restart jobs`, no rebuild.
FROM python:3.12-slim
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt \
    && useradd --uid 1000 --create-home jobs && mkdir /data && chown jobs:jobs /data
USER jobs
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MING_DB=/data/ming.db FUNCTIONS_DIR=/app/functions
WORKDIR /app
CMD ["python", "/app/scheduler.py"]
