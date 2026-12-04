# HookRelay — Architecture (Phase 0 stub)

A webhook delivery service: accept events over HTTP, deliver them as signed
webhooks, retry with backoff, dead-letter and replay. **PostgreSQL is the queue** —
the event row *is* the message. Workers claim rows with `FOR UPDATE SKIP LOCKED`
under a 30-second lease.

## Delivery flow

```
client ──POST /events──▶ api ──INSERT event (status=pending)──▶ postgres
                                                                   │
                                   worker loop: CLAIM (SKIP LOCKED, lease 30s,
                                   attempts+1) ◀────────────────────┘
                                        │
                                        ▼
                                   sender: signed HTTP POST ──▶ customer endpoint
                                        │
                        ┌───────────────┴───────────────┐
                     2xx ok                        non-2xx / error
                        │                               │
                 FINISH status=delivered     FINISH: attempts<max → pending
                                             (reschedule next_attempt_at + backoff)
                                             attempts>=max → dead ──▶ POST /events/{id}/replay
```

## Key design decisions

- **Postgres-as-queue:** one `INSERT` both enqueues and audits in a single transaction (no dual-write problem).
- **`FOR UPDATE SKIP LOCKED` + partial index** (`events_due`): contention-free claims across many workers.
- **Lease + fence token:** `CLAIM` increments `attempts`; `FINISH` is conditional on that exact `attempts` value **and** `status='delivering'`. A stale worker's late `FINISH` is therefore a no-op — this is the fencing-token pattern for lease-based queues.
- **At-least-once delivery** + consumer idempotency (via `Idempotency-Key`), never exactly-once.
- **Full-jitter backoff** (`rand() * ceiling`): spreads retries so workers don't re-synchronise on a recovered endpoint.

## Why each file exists

### `app/` — the service
| File | Why it exists |
|---|---|
| `app/api.py` | FastAPI HTTP API: `/health`, `/endpoints`, `/events`, `/events/{id}`, `/events/{id}/replay`; shared-key auth with constant-time compare; idempotency on `(endpoint_id, idempotency_key)`. |
| `app/core.py` | Pure, I/O-free logic (easy to unit-test): `sign`/`verify` (HMAC-SHA256), `backoff_seconds` (full jitter), `next_status` (pending/delivered/dead). |
| `app/queries.py` | All SQL in one place: `CLAIM`, `FINISH` (fence-token guarded), `REPLAY`, inserts/lookups. |
| `app/schema.sql` | Database schema: `endpoints`, `events` (with status CHECK), and the `events_due` partial index. |
| `app/db.py` | psycopg 3 connection (autocommit, `dict_row`) from `DATABASE_URL`; `init_schema()` applies `schema.sql`. |
| `app/sender.py` | Performs one HTTP POST per attempt with `X-HookRelay-*` signature headers; no-redirect opener; 10s timeout. |
| `app/worker.py` | The delivery loop: `claim → send → finish`, logging one line per attempt. |
| `app/__init__.py` | Marks `app/` as a Python package. |

### `receiver/` — test harness
| File | Why it exists |
|---|---|
| `receiver/receiver.py` | Fake customer server that returns 500 at `FAIL_RATE` probability, to exercise retries/dead-letter end to end. |

### `tests/`
| File | Why it exists |
|---|---|
| `tests/test_core.py` | Unit tests for `core.py`: sign/verify roundtrip + tamper/expiry, backoff bounds (full jitter), status transitions. |
| `tests/test_sender.py` | Unit tests for the sender's request construction. |

### Infra & config
| File | Why it exists |
|---|---|
| `docker-compose.yml` | Orchestrates `db` (Postgres 16), `api`, `worker`, `receiver` with health gates. |
| `Dockerfile` | Builds the single shared app image used by api/worker/receiver. |
| `requirements.txt` | Python dependencies, **pinned to exact versions** for reproducible builds. |
| `.github/workflows/ci.yml` | CI: build images, run unit tests, bring the stack up with `--wait`. |
| `.env.example` | Template for required secrets (`POSTGRES_PASSWORD`, `API_KEY`). |
| `.dockerignore` | Keeps the Docker build context small. |
| `.gitattributes` | Normalises line endings to LF (consistent Docker/CI behaviour on Windows). |
| `.gitignore` | Excludes `.env`, `__pycache__`, and the local `PLAN.md`. |
| `README.md` | Project overview and run instructions. |
| `LICENSE` | MIT license. |
