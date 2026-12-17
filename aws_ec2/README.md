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

## Access

No port is open to the internet except SSH, which is limited to the user's IP in security group
`sg-07fe2bc41dfecf586`. All services listen on 127.0.0.1 only. To use them, open an SSH tunnel:

```
ssh -i ~/.ssh/Stack_MING.pem -L 1880:localhost:1880 -L 3000:localhost:3000 -L 8086:localhost:8086 ubuntu@3.134.200.110
```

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
