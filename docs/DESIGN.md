# HookRelay — Design Note

This note explains *why* HookRelay is built the way it is: why PostgreSQL is the
queue, what "at-least-once" actually buys you, and where this design breaks and
what you would switch to. For the file-by-file map see
[`ARCHITECTURE.md`](ARCHITECTURE.md); for measured numbers see
[`RESULTS.md`](RESULTS.md).

## 1. Why PostgreSQL as the queue

The core decision is that **the event row _is_ the message**. `POST /events` does
one `INSERT` into the `events` table with `status = 'pending'`, and that single
write both *enqueues* the job and *persists the audit record* of it.

This sidesteps the **dual-write problem**. If the queue were a separate system
(Redis, SQS, Kafka) you would have to write the event to your database *and*
publish it to the broker. Those two writes cannot share a transaction, so a crash
between them leaves you with a row and no job (lost delivery) or a job and no row
(orphan). The usual fixes — the transactional outbox pattern, change-data-capture
— exist precisely to paper over this gap. With Postgres-as-queue there is no gap:
one transaction, one source of truth.

Claiming work is contention-free thanks to two Postgres features:

- **`FOR UPDATE SKIP LOCKED`** lets N workers each grab a different batch of due
  rows without blocking each other — a worker skips rows another worker already
  locked instead of waiting on them.
- **A partial index** (`events_due` on due `pending` rows) keeps the claim query
  cheap as the table grows: delivered/dead rows fall out of the index, so the
  worker only ever scans work that is actually due.

The pragmatic argument underneath all of this: **start with the database you
already run.** A webhook service already needs Postgres for customers, endpoints,
and delivery history. Making it the queue too removes an entire moving part
(no broker to deploy, secure, monitor, or keep in sync) until measured load
proves you need one.

## 2. At-least-once delivery (never exactly-once)

A claim is a **30-second lease**, not a permanent assignment. `CLAIM` flips a row
to `status = 'delivering'`, sets a lease expiry, and increments `attempts` — and
that incremented `attempts` value is a **fence token**. `FINISH` only applies if
the row is still `delivering` *and* still at that exact `attempts` value. So if a
worker stalls (GC pause, lost network), its lease expires, the reaper returns the
row to `pending`, and another worker redelivers it; when the original worker wakes
up and tries to `FINISH`, its write is a no-op because the fence token no longer
matches.

This is the fencing-token pattern for lease-based queues, and it is what makes
crash recovery safe. The cost is the honest one: **a crash *after* the HTTP POST
succeeds but *before* `FINISH` commits causes a redelivery.** HookRelay therefore
guarantees *at-least-once*, never *exactly-once* (which is unachievable across an
independent network boundary). We lean into it instead of pretending otherwise:

- Every delivery carries a stable `X-HookRelay-Event-Id`; receivers de-duplicate
  on it.
- Ingestion is idempotent on `(endpoint_id, Idempotency-Key)`, so a client that
  retries `POST /events` does not enqueue a second copy.

The chaos test (`docs/RESULTS.md`) demonstrates this exactly: killing a worker
mid-flood and restarting Postgres under load lost **zero** events and produced
**exactly two** duplicates — the killed worker's two in-flight leases, reaped
after expiry and redelivered.

## 3. Failure handling

- **Classification** (`core.classify`): 5xx, timeouts, and connection errors are
  *transient* and retry; 4xx (except 408/429) is *permanent* and dead-letters
  immediately — no point burning six attempts on a 400.
- **Backoff**: full-jitter exponential (`rand() * ceiling`). Jitter matters at
  scale — without it, every worker retries a recovered endpoint on the same
  schedule and re-synchronises into a thundering herd.
- **Dead-letter + replay**: after `max_attempts` (6) an event becomes `dead` and
  is retained for inspection and bulk `replay-dead`.
- **Circuit breaker + rate limit** (Redis): a broken endpoint's events are
  postponed in milliseconds instead of each burning a 10s timeout, so one bad
  endpoint cannot starve healthy ones. These are *control-plane* state, not the
  durable queue — if Redis is down they fail open (deliver and warn), because
  losing a throttle should never mean losing a delivery.

## 4. Scaling path — where this breaks and what you'd switch to

Postgres-as-queue is the right call for a single service at low-to-moderate
throughput. It is not the right call forever. The honest limits:

- **Sustained thousands of jobs/sec → tuple bloat is the bottleneck.** Every
  `CLAIM`, every retry reschedule, every `FINISH` is an `UPDATE`, and every
  `UPDATE` leaves a dead tuple behind. At high churn the `events` table bloats
  faster than autovacuum reclaims it, and index/scan cost creeps up. Mitigations
  in order of reach: tune autovacuum aggressively on `events`; archive
  delivered/dead rows out of the hot table (at which point `delivery_attempts`,
  which is append-only, becomes your largest table and the first thing to
  partition or roll off). When tuning stops buying headroom, the workload has
  outgrown a relational queue.
- **Fan-out / many independent consumers of the same stream → a log (Kafka).**
  Postgres-as-queue is a *work queue*: each row is claimed by exactly one worker.
  The moment you need the same event delivered to many independent subscribers,
  each tracking its own position, you want a partitioned, replayable log, not row
  locks.
- **Cross-system messaging where producers and consumers don't share the DB → a
  broker (RabbitMQ / SQS).** The whole advantage here — one transaction, one
  database — evaporates once the producer and consumer live in different services
  with different databases. Then a dedicated broker with its own delivery
  semantics is the simpler thing.

The scaling path *within* this design, before any of those rewrites: add workers
(horizontal, contention-free up to DB CPU — see the 1→3→5 worker numbers in
`RESULTS.md`), raise the connection-pool ceilings, and move Postgres to dedicated
hardware with tuned autovacuum. The measured sublinear scaling past the host's
core count is DB claim/commit contention plus a 4-core laptop saturating, not a
design ceiling.

## 5. What's deliberately out of scope

- **Exactly-once delivery** — impossible across an independent network boundary;
  we provide at-least-once + idempotency instead.
- **Authn on `/metrics`, ingress rate limiting on `POST /events`** — this is a
  portfolio baseline, not a hardened edge service; see README "Known limits".
- **Multi-region / HA Postgres** — single-host baseline by design.
