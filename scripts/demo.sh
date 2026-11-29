#!/usr/bin/env bash
# One-command demo pass. Exercises every route and prints the results.
# Use MOCK_SCRAPE=1 to run without touching Apify.
set -euo pipefail
cd "$(dirname "$0")/.."

BASE="${BASE:-http://localhost:8080}"
TOKEN="${AGENT_OWNER_TOKEN:?set AGENT_OWNER_TOKEN}"
H=(-H "Content-Type: application/json" -H "X-Agent-Token: $TOKEN")
jq() { python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin), indent=2)[:1800])'; }

echo "== healthz ==";            curl -s "$BASE/healthz" | jq
echo "== mine/run ==";           curl -s -X POST "${H[@]}" -d '{"limit_per_side":250}' "$BASE/mine/run" | jq
echo "== mine/queue ==";         curl -s "$BASE/mine/queue?limit=6" | jq
echo "== hooklab/refresh ==";    curl -s -X POST "${H[@]}" -d '{"limit":120}' "$BASE/hooklab/refresh" | jq
echo "== hooklab/rewrite ==";    curl -s -X POST "${H[@]}" \
  -d '{"draft":"heres my editing workflow"}' "$BASE/hooklab/rewrite" | jq
