# MING stack on EC2 (replaces CDF)

Phase 2 of the CDF exit plan (see `../TODO.md`, "PRIORITY 1"). The stack runs Mosquitto, InfluxDB, Node-RED and
Grafana in Docker Compose on EC2 `i-0cae6551cfe9af107` ("Stack MING").

**The instance:**
- region **us-east-2**, type t3.medium (CPU credits unlimited), Ubuntu 24.04;
- Elastic IP 3.134.200.110, key pair `Stack_MING` (`~/.ssh/Stack_MING.pem` on the user's PC);
- deployed under `/home/ubuntu/ming` as compose project `ming`.

## How data gets in

```
Optix Edge --MQTT--> AWS IoT Core us-east-2 (topic Superenvases/#)
                         \--> CDF hosted extractor (until CDF closes)
                         \--> Mosquitto bridge on the EC2 --> Node-RED --> InfluxDB
```

- **The Optix publishes to IoT Core in us-east-2.** The us-east-1 endpoint gets nothing.
- **The bridge is an IoT thing:** `superenvases-ec2-bridge` in us-east-2.
  - Its certificate is in `certs/`, which is git-ignored; the ARN is in `certs/certificate_arn.txt`.
  - Its policy is `superenvases-ec2-bridge-policy` (`iot_policy.json`). It allows connecting only as
    `superenvases-ec2-bridge` and only subscribing to / receiving `Superenvases/*`; it cannot publish.
- **Persistent session:** the bridge connects with `cleansession false` and QoS 1. IoT Core queues messages
  while the EC2 is down, by default for 1 hour.
- **Payload:** `{"Records":[{"TagName":..., "Value": number|null}, ...]}`. Note the capital `R`, and that
  `Value` can be `null`.

## Scheduled jobs (the former Cognite Functions)

The `jobs` container runs `hourly_production_report`, `shift_reconciler` and `production_reports_to_s3` with their
CDF code unchanged (copied from `../functions/`). `jobs/ming_client` stands in for the CogniteClient:

- datapoints are read from and written to InfluxDB, with a token limited to bucket `superenvases`
  (`JOBS_INFLUX_TOKEN`);
- events, assets and time-series metadata live in SQLite, `/data/ming.db` in volume `ming_jobs_data`;
- the events table has an `origin` column: `cdf_export`, `cdf` (loaded from CDF) or `ec2` (written here).

`jobs/scheduler.py` holds the schedule, in UTC:

| Job | When | Notes |
| --- | --- | --- |
| hourly report | minute 2 of every hour | CDF ran at minute 0 |
| reconciler | 10:15 and 22:15 UTC | 06:15 and 18:15 at the plant |
| S3 export | every 15 min | |

How to run and change them:

- **Deploy code:** `bash jobs/deploy_jobs.sh` (add `--build` if `Dockerfile` or `requirements.txt` changed).
- **Run by hand:** `docker exec jobs python /app/run_job.py <job> '{"dry_run": true}'`.
- **Logs:** `docker logs jobs`.
- **Turn a job off:** `JOBS_DISABLED=a,b` in `.env`, then `docker compose up -d jobs`.
- **S3 prefix:** the export writes to `JOBS_S3_PREFIX`. That is `production_hourly_ec2` while comparing.
  Athena, and so the client's Grafana, only reads `production_hourly/`.
- **S3 permission:** the S3 export needs the instance role to have `jobs/s3_role_policy.json`.
- **Seeding the volume** (done once, 2026-12-16):
  1. `python jobs/load_from_export.py <export dir> data_exports/ming/ming.db` loads the export plus the events CDF
     changed afterwards. Use `--delta-only` on a file that already has the export.
  2. Copy the file into an empty `ming_jobs_data` volume, owned by uid 1000.
- **Phase-3 gate:** `python jobs/compare_events.py --from YYYY-MM-DD [--to ...]`. It compares the EC2's events with
  CDF's, for shifts both reconcilers have closed.

## Streamlit apps (the former Fusion apps)

Container `apps` runs the Fusion apps **unchanged** through `planta_local/run_app.py` with
`PLANT_DATA_SOURCE=ming`: each app's own `cdf_service.py` gets `planta_local/local_services/ming/cdf_auth.py`, whose
client reads events from the jobs' SQLite file and datapoints from InfluxDB (`jobs/ming_client`, async wrapper).
All are read-only (`PLANT_READ_ONLY=1`) and re-read their data every `APPS_REFRESH_S` seconds (60).

| Port | App |
|------|-----|
| 8501 | Línea 1 - Vista de Planta (`linea1_plant_view`) |
| 8502 | Línea 3 - Vista de Planta (`linea3_plant_view`) |
| 8503 | Reporte de Producción (`streamlit`) |
| 8504 | Overview (`overview_dashboard`) |

- **Deploy:** from `aws_ec2/`, `bash apps/deploy_apps.sh` (code only) or `--build` (requirements changed).
- **InfluxDB token:** `APPS_INFLUX_TOKEN`, read access to bucket `superenvases` only.
- **Logs:** `docker logs -f apps`. `apps/launch.py` restarts any app that dies.
- The ports listen on 127.0.0.1 only (tunnel below). Publishing them (HTTPS behind Caddy) is still pending.

## Access

No port is open to the internet except SSH, which is limited to the user's IP in security group
`sg-07fe2bc41dfecf586`. All services listen on 127.0.0.1 only. To use them, open an SSH tunnel:

```
ssh -i ~/.ssh/Stack_MING.pem -L 1880:localhost:1880 -L 3000:localhost:3000 -L 8086:localhost:8086 ubuntu@3.134.200.110
```

(add `-L 18501:localhost:8501` ... `-L 18504:localhost:8504` for the Streamlit apps; 185xx locally so they don't
clash with a local planta_local on 8501-8503.)

then browse http://localhost:1880 (Node-RED), http://localhost:3000 (Grafana, user `admin`) and
http://localhost:8086 (InfluxDB, user `admin`, org `ingedaca`, bucket `superenvases`).

Passwords and the InfluxDB token are in `.env`, which is git-ignored; it is the same file locally and on the
server. The local MQTT user is `nodered`.

## Deploy or change

1. Edit the files here.
2. Copy them: `scp -i ~/.ssh/Stack_MING.pem docker-compose.yml .env ubuntu@3.134.200.110:ming/`.
3. Restart: `ssh ... 'cd ~/ming && sudo docker compose up -d'`.

Notes:
- After copying certificates or `mosquitto/`, run `sudo chown -R 1883:1883 certs mosquitto/passwd` (the
  Mosquitto user).
- Image versions are pinned; change them on purpose, never `:latest`.

## Backups

There are two daily backups:

| What | How | When | Kept |
| --- | --- | --- | --- |
| Whole disk (`vol-0423ad3109b821915`, tag `Backup=stack-ming-daily`) | EBS snapshot by DLM policy `policy-007d9a3bcfb25869f` | 08:30 UTC | last 7 |
| InfluxDB (`influx backup`), Node-RED `/data` (without node_modules), Grafana volume, compose and Mosquitto config | `backup/backup_daily.sh`, from root's cron at 08:00 UTC, log in `/var/log/stack-ming-backup.log` | 08:00 UTC | 30 days in `s3://ingedaca-polar-cdf-export/backups/stack-ming/` (lifecycle rule), 3 on local disk |

The upload uses the instance role `stack-ming-ec2`, not keys. Its only permission is `s3:PutObject` on
`ingedaca-polar-cdf-export/backups/stack-ming/*`. The instance metadata hop limit is 2, so containers can read the
role.

**Restore InfluxDB:**

1. Download the tar.gz from S3 and extract it.
2. Run `docker cp ./influxdb influxdb:/tmp/rs`.
3. Run `docker exec influxdb influx restore /tmp/rs --full --token <token>`.

**Restore the whole machine:** create a volume from the latest `stack-ming-daily` snapshot and attach it.
