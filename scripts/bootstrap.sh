#!/usr/bin/env bash
# Run INSIDE the Sprite:  bash scripts/bootstrap.sh
# Installs dependencies and verifies the connector gateway is reachable.
set -euo pipefail

cd "$(dirname "$0")/.."

echo "==> python: $(python3 --version)"
python3 -m pip install --quiet --upgrade pip
# Ubuntu 26.04 ships a managed Python; --break-system-packages keeps pip happy.
python3 -m pip install --quiet --break-system-packages -r requirements.txt
echo "==> dependencies installed"

if [ ! -f .env ]; then
  cp .env.example .env
  echo "==> wrote .env from .env.example — edit OWN_CHANNELS, RIVAL_CHANNELS, NICHE, AGENT_OWNER_TOKEN"
fi

mkdir -p data

echo "==> connector discovery (no Authorization header is sent):"
# Only works from inside a running Sprite. From a laptop this returns 401.
curl -s --max-time 20 https://api.sprites.dev/v1/gateway/list \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps(d, indent=2)[:2000])' \
  || echo "   discovery failed — add connectors in the Fly dashboard and grant this Sprite access"

echo
echo "Next:  bash scripts/service.sh"
