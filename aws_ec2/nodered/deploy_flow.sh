#!/bin/bash
# Deploys ingest_flow.json to the EC2's Node-RED (full deploy: replaces all flows), filling the MQTT password from .env.
# Run from aws_ec2/:  bash nodered/deploy_flow.sh
set -e
K=~/.ssh/Stack_MING.pem; H=ubuntu@3.134.200.110
MP=$(grep MQTT_NODERED_PASSWORD .env | cut -d= -f2)
sed "s/__MQTT_PASSWORD__/$MP/" nodered/ingest_flow.json | ssh -i $K $H 'cat > /tmp/flow.json && curl -s -o /dev/null -w "deploy HTTP %{http_code}\n" -X POST http://127.0.0.1:1880/flows -H "Content-Type: application/json" -H "Node-RED-Deployment-Type: full" --data-binary @/tmp/flow.json; rm -f /tmp/flow.json'
