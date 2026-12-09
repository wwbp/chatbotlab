#!/usr/bin/env bash
# db-tunnel.sh [environment] [local port]: forward a local port to the private
# database through an app server, with AWS Session Manager. Leave it running,
# then point any MySQL client at 127.0.0.1:<local port>. Ctrl-C closes it.
# Needs: AWS credentials for the account, and the session-manager-plugin.
set -euo pipefail
ENV="${1:-production}"; PORT="${2:-3307}"; P="chatbotlab-${ENV}"
INSTANCE=$(aws elasticbeanstalk describe-environment-resources --environment-name "${P}-env" \
  --query 'EnvironmentResources.Instances[0].Id' --output text)
HOST=$(aws rds describe-db-instances --db-instance-identifier "${P}-database" \
  --query 'DBInstances[0].Endpoint.Address' --output text)
echo "Tunnel: 127.0.0.1:${PORT} -> ${HOST}:3306 through ${INSTANCE}"
exec aws ssm start-session --target "$INSTANCE" \
  --document-name AWS-StartPortForwardingSessionToRemoteHost \
  --parameters "host=${HOST},portNumber=3306,localPortNumber=${PORT}"
