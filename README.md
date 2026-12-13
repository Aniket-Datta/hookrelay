# HookRelay

Accepts events over HTTP and delivers them as signed webhooks, retrying when the receiver fails.

<p align="center">
  <img src="docs/demo.gif" alt="HookRelay reliability demo: failure -> retry -> dead -> replay -> recovery">
</p>

## Architecture

```mermaid
flowchart LR
    client[Client] -->|POST /events| api[API<br/>FastAPI]
    api -->|INSERT event<br/>status=pending| pg[(PostgreSQL<br/>the queue)]
    worker[Worker pool<br/>scale N] -->|CLAIM<br/>FOR UPDATE SKIP LOCKED<br/>30s lease| pg
    worker -->|signed HTTP POST<br/>X-HookRelay-*| ep[Customer endpoint]
    ep -->|2xx / non-2xx / error| worker
    worker -->|FINISH: delivered / retry / dead<br/>+ append delivery_attempt| pg
    worker -.->|rate-limit + circuit-breaker state<br/>fail-open or fail-closed| redis[(Redis)]
    api -.->|GET /metrics gauges| prom[Prometheus + Grafana<br/>profile: observability]
    worker -.->|:9001 counters/histogram| prom
```

The event row **is** the message — one `INSERT` enqueues and audits it in a single
transaction, and workers claim due rows contention-free with `FOR UPDATE SKIP
LOCKED` under a 30-second lease. See [`docs/DESIGN.md`](docs/DESIGN.md) for the
rationale, the at-least-once guarantee, and the scaling path (where this breaks
and what you'd switch to).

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

## Example flow: failure → retry → dead → replay → recovery
With the fake receiver failing every delivery (`FAIL_RATE=1`), one event walks the
whole reliability path. `scripts/demo.sh` runs it end to end against a running stack:
```bash
docker compose up -d --build
./scripts/demo.sh        # mints a customer, forces failures, then recovers the endpoint
```
What you observe:
1. **Send** — `POST /events` returns `202`; the event is `pending`.
2. **Retry** — the worker delivers, the receiver returns `500`, so the event goes
   back to `pending` with `next_attempt_at` pushed out by jittered backoff. Each try
   appends a row to `/events/{id}/attempts`.
3. **Dead** — after 6 failed attempts the event is `dead` (visible via
   `GET /events?status=dead`); it is retained, not dropped.
4. **Replay & recovery** — set the receiver healthy (`FAIL_RATE=0`), then
   `POST /endpoints/{id}/replay-dead`; the worker redelivers and the event becomes
   `delivered`. The full timeline — every 500, every backoff, the final 200 — stays
   in the attempts log.

## Design
See [`docs/DESIGN.md`](docs/DESIGN.md) for the full rationale and scaling path; the highlights:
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
- **Rate limiting:** a per-endpoint token bucket in Redis (`RATE_LIMIT_RPS`/`RATE_LIMIT_BURST`, default 50/100) caps delivery rate. A rate-limited event is rescheduled without consuming a retry attempt. Ingress is also capped per customer on `POST /events` (`INGRESS_RATE_LIMIT_RPS`/`INGRESS_RATE_LIMIT_BURST`, default 500/1000); over-limit requests get `429` with a `Retry-After` header.
- **Circuit breaker:** after `CB_FAIL_THRESHOLD` consecutive transient failures (default 5) an endpoint's circuit opens for `CB_COOLDOWN_SECONDS` (default 30); its events are postponed in milliseconds instead of burning a 10s timeout each, so a broken endpoint cannot starve healthy ones. One half-open probe is admitted after cooldown; success closes the circuit, failure re-opens it. Permanent 4xx does not trip it. If Redis is down the limiter and breaker default to fail-open (deliver, warn); set `REDIS_FAIL_MODE=closed` to fail-closed instead (postpone by `REDIS_DOWN_RETRY_SECONDS`).
- **Structured logs:** every log line is a single JSON object (`ts`, `level`, `logger`, `msg` plus context such as `event_id`, `endpoint_id`, `status`, `duration_ms`, `reason`) for easy ingestion.
- **Metrics:** the API exposes scrape-time gauges at `GET /metrics` (queue depth by status, oldest pending age, open circuits); the worker exposes counters and a delivery-duration histogram on `:9001` (`WORKER_METRICS_PORT`). Success rate, attempts/sec and p50/p95 latency are derived in Grafana. `GET /metrics` is open by default (so the bundled Prometheus can scrape it); set `METRICS_API_KEY` to require it via `X-API-Key` or `Authorization: Bearer`.
- **Schema migrations:** the schema is owned by Alembic migrations run by a one-shot `migrate` service; the API no longer mutates the schema at startup.
- **Connection pooling:** the API and worker use `psycopg_pool` (`DB_POOL_MIN`/`DB_POOL_MAX`), which also gives automatic reconnection.
- **Graceful shutdown:** the worker traps `SIGTERM`/`SIGINT`, finishes the in-flight attempt, and exits cleanly within its 15s stop grace (a fence-guarded `FINISH` plus the 30s lease make this safe).

## Observability
The Prometheus + Grafana stack lives behind a compose profile so the default stack stays lean:
```bash
docker compose --profile observability up -d
```
- Grafana: http://localhost:3000 (anonymous admin) — provisioned "HookRelay" dashboard shows a receiver outage (queue depth climbs, circuit opens) and recovery (delivered climbs).
- Prometheus: http://localhost:9090 — scrapes the API and worker.

## Load & failure testing
Measured on a single laptop (Intel i5-1135G7, 4C/8T) with everything in Docker Compose; see [`docs/RESULTS.md`](docs/RESULTS.md) for machine specs, settings, method, and raw artifacts (`docs/audit-*.json`, `docs/load-*.txt`). Throughput and delivery-delay percentiles come from the database (the source of truth), not the load generator.

| workers | throughput (ev/s) | p50 delay (s) | p95 delay (s) | duplicates | lost |
|--------:|------------------:|--------------:|--------------:|-----------:|-----:|
| 1 | 45.1 | 27.115 | 52.589 | 0 | 0 |
| 3 | 93.2 | 11.619 | 18.909 | 0 | 0 |
| 5 | 115.9 | 6.141 | 11.899 | 0 | 0 |

- **Correctness under chaos:** killing a worker mid-flood and restarting Postgres under load delivered every event (**lost = 0**); the dead worker's two in-flight leases expired, were reaped, and were redelivered — exactly **2 duplicates**, the designed at-least-once outcome.
- **Retries & dead-letter:** at `FAIL_RATE=0.5`, transient `500`s retried with backoff and events whose 6 attempts all failed moved to `dead` — nothing lost, nothing retried forever.
- **Tuned fix:** shrinking the worker idle-poll slice (100 ms → 10 ms) improved 3-worker throughput 93.2 → 96.5 ev/s and cut p95 delay 18.9 → 16.6 s.
- **Batch-claim + LISTEN/NOTIFY (v1.2):** leasing up to 20 rows per claim and waking idle workers on a Postgres `NOTIFY` (instead of polling) lifted 3-worker throughput **+20.6%** (81.2 → 97.9 ev/s) and collapsed 5-worker delivery delay (**p50 −81%, p95 −74%**); single-event idle pickup latency dropped to **~32 ms**. Full before/after in [`docs/RESULTS.md`](docs/RESULTS.md).

The load generator lives behind a compose profile so CI never runs it:
```bash
docker compose --profile load run --rm -e LOAD_EVENTS=3000 -e LOAD_ENDPOINTS=5 \
  load locust -f locustfile.py --headless -u 30 -r 30 --run-time 5m --host http://api:8000
```

## Known limits
- `GET /metrics` is open by default (opt-in auth via `METRICS_API_KEY`) so the bundled Prometheus can scrape it without credentials.
- Redis limiter/breaker default to fail-open: if Redis is down, deliveries proceed unthrottled unless `REDIS_FAIL_MODE=closed`.
- Throughput is a single-host relative baseline, not a tuned datacenter benchmark.
- At-least-once by design, so receivers must de-duplicate on `X-HookRelay-Event-Id`; sustained thousands/sec would hit Postgres tuple-bloat limits ([`docs/DESIGN.md`](docs/DESIGN.md) covers the switch-over points).

## Highlights
Measured on a single laptop (Intel i5-1135G7, 4C/8T), everything in Docker Compose:
- Built an at-least-once webhook delivery service on **PostgreSQL-as-queue** (`FOR UPDATE SKIP LOCKED` claims under a 30s lease with fence tokens), scaling **45 → 116 events/s** as workers went 1 → 5 and cutting p95 delivery delay **52.6 s → 11.9 s**.
- Pushed throughput and latency further with **batch-claim** (lease up to 20 rows per round trip) and **Postgres LISTEN/NOTIFY** wake-ups: +20.6% throughput at 3 workers, 5-worker delivery-delay p50 **−81%**, and idle pickup latency down to **~32 ms**.
- Proved correctness under failure: killing a worker mid-flood and restarting Postgres under load delivered **every event (0 lost)** with exactly the designed 2 duplicate redeliveries; transient `500`s retried with jittered backoff and dead-lettered after 6 attempts.
- Shipped it production-shaped — HMAC-signed deliveries, Fernet-encrypted secrets with rotation, SSRF guard with DNS-rebinding protection, Redis circuit breaker + token-bucket rate limiter (configurable fail-open/closed) with per-customer ingress limiting, structured JSON logs, and Prometheus/Grafana observability.
