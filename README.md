# HookRelay

Accepts events over HTTP and delivers them as signed webhooks, retrying when the receiver fails.

## Run
```bash
cp .env.example .env        # set POSTGRES_PASSWORD, ADMIN_API_KEY, ENCRYPTION_KEY
docker compose up --build
```
`ENCRYPTION_KEY` must be a valid Fernet key (comma-separate multiple keys to rotate):
```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

## Try it
The `ADMIN_API_KEY` mints customers; each customer gets its own key (shown once) that
authorizes the data routes. Customers are isolated — one cannot see another's events.
```bash
export ADMIN_API_KEY=change-me        # same as in .env
# 1. mint a customer -> returns {"id":..., "api_key":"..."} (store the api_key, shown once)
curl -X POST localhost:8000/customers -H "X-API-Key: $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' -d '{"name":"acme"}'
export KEY=<api_key from above>

# 2. register an endpoint (its signing secret is encrypted at rest) and send an event
curl -X POST localhost:8000/endpoints -H "X-API-Key: $KEY" \
  -H 'Content-Type: application/json' -d '{"url":"http://receiver:9000/"}'
curl -X POST localhost:8000/events -H "X-API-Key: $KEY" \
  -H 'Idempotency-Key: order-1' -H 'Content-Type: application/json' \
  -d '{"endpoint_id":1,"payload":{"order":1}}'

curl localhost:8000/events/1 -H "X-API-Key: $KEY"
curl localhost:8000/events/1/attempts -H "X-API-Key: $KEY"       # full delivery timeline
curl "localhost:8000/events?status=dead&limit=50" -H "X-API-Key: $KEY"
curl -X POST localhost:8000/endpoints/1/replay-dead -H "X-API-Key: $KEY"   # bulk replay
curl -X POST localhost:8000/endpoints/1/rotate-secret -H "X-API-Key: $KEY" # rotate signing secret
docker compose logs -f worker receiver
docker compose up -d --scale worker=3
```

## Design
- **PostgreSQL as the queue:** the event is stored and queued in one write. Workers claim rows with `FOR UPDATE SKIP LOCKED`.
- **At-least-once delivery:** a crash after sending can cause a repeat, so receivers should de-duplicate on `X-HookRelay-Event-Id`.
- **Crash recovery:** a claim is a 30 second lease.
- **Retries:** exponential backoff with jitter; after 6 attempts the event is `dead` and can be replayed.
- **Failure classification:** transient failures (5xx, timeout, connection error) retry; permanent 4xx (except 408/429) dead-letter immediately.
- **Delivery history:** every attempt is recorded append-only (code, error, duration) so you can reconstruct the full timeline of any event.
- **Signature:** HMAC-SHA256 of `timestamp.body`, sent as space-separated `v1,<hex>` tokens. During a rotation grace window the current and previous secrets are both sent so receivers can switch without downtime.
- **Multi-tenant:** `ADMIN_API_KEY` mints customers; per-customer keys are stored hashed (SHA-256). Every data route is scoped by customer — cross-customer access returns 404.
- **SSRF guard:** deliveries resolve the target hostname, reject private/loopback/link-local/metadata addresses, and pin the socket to the validated IP (defeats DNS rebinding). Set `ALLOW_PRIVATE_TARGETS=true` in dev so the in-cluster receiver is reachable.
- **Secrets at rest:** endpoint signing secrets are encrypted with Fernet (`ENCRYPTION_KEY`); `MultiFernet` supports key rotation.
- **Payload limit:** requests over `MAX_PAYLOAD_BYTES` (default 1 MiB) are rejected with 413.

## Known limits / next steps
- Per-endpoint rate limits and circuit breaking using Redis
- Load test: throughput, p95 delivery delay, worker-kill recovery
- Connection pooling, schema migrations, structured logs + metrics
