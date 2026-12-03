# HookRelay

Accepts events over HTTP and delivers them as signed webhooks, retrying when the receiver fails.

## Run
```bash
cp .env.example .env        # change both values
docker compose up --build
```

## Try it
```bash
export API_KEY=change-me    # same as in .env
curl -X POST localhost:8000/endpoints -H "X-API-Key: $API_KEY" \
  -H 'Content-Type: application/json' -d '{"url":"http://receiver:9000/"}'
curl -X POST localhost:8000/events -H "X-API-Key: $API_KEY" \
  -H 'Idempotency-Key: order-1' -H 'Content-Type: application/json' \
  -d '{"endpoint_id":1,"payload":{"order":1}}'
curl localhost:8000/events/1 -H "X-API-Key: $API_KEY"
docker compose logs -f worker receiver
docker compose up -d --scale worker=3
```

## Design
- **PostgreSQL as the queue:** the event is stored and queued in one write. Workers claim rows with `FOR UPDATE SKIP LOCKED`.
- **At-least-once delivery:** a crash after sending can cause a repeat, so receivers should de-duplicate on `X-HookRelay-Event-Id`.
- **Crash recovery:** a claim is a 30 second lease.
- **Retries:** exponential backoff with jitter; after 6 attempts the event is `dead` and can be replayed.
- **Signature:** HMAC-SHA256 of `timestamp.body`.

## Known limits / next steps
- Block private and internal target addresses (SSRF) before exposing this to untrusted users
- Per-endpoint rate limits using Redis
- Attempt history table and dead-letter listing
- Database integration tests
- Load test: throughput, p95 delivery delay, worker-kill recovery
- Connection pooling, schema migrations, secret encryption
