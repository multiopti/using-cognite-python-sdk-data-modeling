#!/bin/bash
# Copies the jobs code (ming_client, scheduler, runner) and the three migrated functions to the EC2, plus the compose
# file, then (re)starts the jobs container. Run from aws_ec2/:  bash jobs/deploy_jobs.sh [--build]
# The functions are copied from ../functions as they are in this repo: the same code CDF ran.
set -euo pipefail
K=~/.ssh/Stack_MING.pem; H=ubuntu@3.134.200.110
FUNCS="hourly_production_report shift_reconciler production_reports_to_s3"
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/jobs/functions"
cp jobs/Dockerfile jobs/requirements.txt jobs/run_job.py jobs/scheduler.py "$STAGE/jobs/"
cp -r jobs/ming_client "$STAGE/jobs/"
for f in $FUNCS; do
  mkdir -p "$STAGE/jobs/functions/$f"
  cp ../functions/$f/*.py "$STAGE/jobs/functions/$f/"
done
find "$STAGE" -name __pycache__ -prune -exec rm -rf {} +
cp docker-compose.yml "$STAGE/"
tar -C "$STAGE" -czf - . | ssh -i $K $H 'set -e; cd /home/ubuntu/ming; rm -rf jobs.new; mkdir jobs.new; tar -C jobs.new -xzf -;
  mv jobs.new/docker-compose.yml .; rm -rf jobs; mv jobs.new/jobs jobs; rmdir jobs.new; echo "copied: $(find jobs -type f | wc -l) files"'
if [ "${1:-}" = "--build" ]; then
  ssh -i $K $H 'cd /home/ubuntu/ming && docker compose build -q jobs && docker compose up -d jobs'
else
  ssh -i $K $H 'cd /home/ubuntu/ming && docker compose up -d jobs && docker compose restart jobs'
fi
