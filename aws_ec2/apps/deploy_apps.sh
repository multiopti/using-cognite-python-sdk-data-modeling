#!/bin/bash
# Copies the Fusion apps (unchanged), planta_local/run_app.py with the MING cdf_auth stand-in, the ming_client package
# and the compose file to the EC2, then (re)starts the apps container. Run from aws_ec2/:  bash apps/deploy_apps.sh [--build]
set -euo pipefail
K=~/.ssh/Stack_MING.pem; H=ubuntu@3.134.200.110
APPS="linea1_plant_view linea3_plant_view streamlit overview_dashboard"
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
C="$STAGE/apps/code"
mkdir -p "$C/planta_local/local_services/ming" "$C/ming"
cp apps/Dockerfile apps/requirements.txt "$STAGE/apps/"
cp apps/launch.py "$C/"
cp ../planta_local/run_app.py "$C/planta_local/"
cp ../planta_local/local_services/ming/cdf_auth.py "$C/planta_local/local_services/ming/"
cp -r jobs/ming_client "$C/ming/"
for a in $APPS; do
  mkdir -p "$C/$a"
  cp ../$a/*.py "$C/$a/"
  cp ../$a/*.png "$C/$a/" 2>/dev/null || true
done
find "$STAGE" -name __pycache__ -prune -exec rm -rf {} +
cp docker-compose.yml "$STAGE/"
tar -C "$STAGE" -czf - . | ssh -i $K $H 'set -e; cd /home/ubuntu/ming; rm -rf apps.new; mkdir apps.new; tar -C apps.new -xzf -;
  mv apps.new/docker-compose.yml .; rm -rf apps; mv apps.new/apps apps; rmdir apps.new; echo "copied: $(find apps -type f | wc -l) files"'
if [ "${1:-}" = "--build" ]; then
  ssh -i $K $H 'cd /home/ubuntu/ming && docker compose build -q apps && docker compose up -d apps'
else
  ssh -i $K $H 'cd /home/ubuntu/ming && docker compose up -d apps && docker compose restart apps'
fi
