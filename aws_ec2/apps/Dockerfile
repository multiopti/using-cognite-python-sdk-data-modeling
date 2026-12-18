# Runtime for the Fusion Streamlit apps in MING mode. The code is NOT baked in: docker-compose mounts ./apps/code at
# /app (read-only), so a code change is a copy + `docker compose restart apps`, no rebuild. uid 1000 like the jobs
# container, since both open the SQLite file in the shared ming_jobs_data volume.
FROM python:3.12-slim
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt \
    && useradd --uid 1000 --create-home apps
USER apps
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1 MING_DB=/data/ming.db MING_CLIENT_DIR=/app/ming \
    PLANT_DATA_SOURCE=ming PLANT_READ_ONLY=1
WORKDIR /app
CMD ["python", "/app/launch.py"]
