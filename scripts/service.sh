#!/usr/bin/env bash
# Register the agent as a Sprite service so it survives sleep, wake and crashes,
# and so the Sprite's URL wakes it on the next request.
set -euo pipefail

cd "$(dirname "$0")/.."
APP_DIR="$(pwd)"
NAME="${SERVICE_NAME:-quarry}"

sprite-env services delete "$NAME" 2>/dev/null || true

sprite-env services create "$NAME" \
  --cmd python3 \
  --args "-m,uvicorn,app.main:app,--host,0.0.0.0,--port,8080" \
  --dir "$APP_DIR" \
  --http-port 8080

echo "==> service '$NAME' created"
sprite-env services get "$NAME" || true
echo
echo "logs:   tail -f /.sprite/logs/services/$NAME.log"
echo "local:  curl -s localhost:8080/healthz"
