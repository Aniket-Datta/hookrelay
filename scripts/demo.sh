#!/usr/bin/env bash
# Demo: failure -> retry -> dead -> replay -> recovery.
#
# Walks one event through the whole reliability path against a running stack:
#   docker compose up -d --build
#   ./scripts/demo.sh
#
# Requires curl and jq on the host. ADMIN_API_KEY defaults to the value in the
# quickstart; override it (and API) to match your .env:
#   ADMIN_API_KEY=... API=http://localhost:8000 ./scripts/demo.sh
set -euo pipefail

API=${API:-http://localhost:8000}
ADMIN_API_KEY=${ADMIN_API_KEY:-change-me}

say() { printf '\n=== %s ===\n' "$1"; }

say "1. make the receiver fail every delivery (and disable the breaker so the demo shows pure retry/backoff)"
FAIL_RATE=1 CB_FAIL_THRESHOLD=100000 docker compose up -d --force-recreate receiver worker >/dev/null

say "2. mint a customer and register an endpoint"
KEY=$(curl -fsS -X POST "$API/customers" -H "X-API-Key: $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' -d '{"name":"demo"}' | jq -r .api_key)
EP=$(curl -fsS -X POST "$API/endpoints" -H "X-API-Key: $KEY" \
  -H 'Content-Type: application/json' -d '{"url":"http://receiver:9000/"}' | jq -r .id)
echo "endpoint id = $EP"

say "3. send one event"
EV=$(curl -fsS -X POST "$API/events" -H "X-API-Key: $KEY" \
  -H "Idempotency-Key: demo-$(date +%s)" -H 'Content-Type: application/json' \
  -d "{\"endpoint_id\":$EP,\"payload\":{\"hello\":\"world\"}}" | jq -r .id)
echo "event id = $EV"

say "4. watch it retry and dead-letter (6 attempts on jittered backoff)"
for _ in $(seq 1 60); do
  STATUS=$(curl -fsS "$API/events/$EV" -H "X-API-Key: $KEY" | jq -r .status)
  echo "status=$STATUS"
  [ "$STATUS" = "dead" ] && break
  sleep 3
done
echo "-- attempt timeline (every 500, each backoff):"
curl -fsS "$API/events/$EV/attempts" -H "X-API-Key: $KEY" | jq -c '.items[]'

say "5. heal the receiver and replay the dead event"
FAIL_RATE=0 docker compose up -d --force-recreate receiver >/dev/null
curl -fsS -X POST "$API/endpoints/$EP/replay-dead" -H "X-API-Key: $KEY" >/dev/null

say "6. watch it recover to delivered"
for _ in $(seq 1 20); do
  STATUS=$(curl -fsS "$API/events/$EV" -H "X-API-Key: $KEY" | jq -r .status)
  echo "status=$STATUS"
  [ "$STATUS" = "delivered" ] && break
  sleep 2
done
echo "-- final timeline (the 500s, then the 200):"
curl -fsS "$API/events/$EV/attempts" -H "X-API-Key: $KEY" | jq -c '.items[]'

say "done: failure -> retry -> dead -> replay -> recovery"
