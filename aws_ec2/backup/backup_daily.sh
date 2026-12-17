#!/bin/bash
# Daily backup of the MING stack's data to S3 (run by root's cron on the EC2, see README.md).
# InfluxDB: native `influx backup` (consistent while running). Node-RED: the /data volume (flows, credentials).
# Grafana: its volume (grafana.db, plugins). Jobs: ming.db (SQLite). Uploads one tar.gz to s3://ingedaca-polar-cdf-export/backups/stack-ming/
# with the EC2's instance role (PutObject on that prefix only). S3 deletes them after 30 days; 3 stay on local disk.
set -euo pipefail
cd /home/ubuntu/ming
STAMP=$(date -u +%Y%m%d_%H%M)
WORK=/home/ubuntu/backups/work_$STAMP
OUT=/home/ubuntu/backups/stack-ming_$STAMP.tar.gz
mkdir -p "$WORK"
TOKEN=$(grep INFLUX_ADMIN_TOKEN .env | cut -d= -f2 | tr -d '\r')
docker exec influxdb rm -rf /tmp/bk
docker exec influxdb influx backup /tmp/bk --token "$TOKEN" >/dev/null
docker cp influxdb:/tmp/bk "$WORK/influxdb"
docker exec influxdb rm -rf /tmp/bk
tar -C /var/lib/docker/volumes/ming_nodered_data/_data -czf "$WORK/nodered_data.tar.gz" --exclude=node_modules .
tar -C /var/lib/docker/volumes/ming_grafana_data/_data -czf "$WORK/grafana_data.tar.gz" .
# Jobs: online SQLite backup of ming.db (events, assets, time-series metadata), consistent while jobs write
docker exec jobs python -c "import sqlite3; d=sqlite3.connect('/data/backup.db'); sqlite3.connect('/data/ming.db').backup(d); d.close()"
docker cp jobs:/data/backup.db "$WORK/ming.db"
docker exec jobs rm -f /data/backup.db
cp docker-compose.yml mosquitto/mosquitto.conf "$WORK/"
tar -C "$WORK" -czf "$OUT" .
rm -rf "$WORK"
docker run --rm --network host -v /home/ubuntu/backups:/b:ro amazon/aws-cli:2.22.35 \
  s3 cp "/b/$(basename "$OUT")" "s3://ingedaca-polar-cdf-export/backups/stack-ming/$(basename "$OUT")" --only-show-errors
ls -1t /home/ubuntu/backups/stack-ming_*.tar.gz | tail -n +4 | xargs -r rm -f
echo "$(date -u +%FT%TZ) OK $(basename "$OUT") $(du -h "$OUT" | cut -f1)"
