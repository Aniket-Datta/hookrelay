import logging
import os
import random
import signal
import time
from datetime import datetime, timezone

from app import breaker, crypto, db, logging_config, metrics, queries, ratelimit
from app.core import backoff_seconds, classify, next_status
from app.sender import send

logging_config.configure()
log = logging.getLogger("worker")

_stop = False

CLAIM_BATCH_SIZE = int(os.environ.get("CLAIM_BATCH_SIZE", "20"))
IDLE_TIMEOUT = float(os.environ.get("IDLE_TIMEOUT_SECONDS", "1.0"))


def _request_stop(signum, _frame):
    global _stop
    _stop = True
    log.info("shutdown signal received", extra={"signal": signum})


def _signing_secrets(job) -> list:
    secrets = [crypto.decrypt(job["secret_current"])]
    expires_at = job["secret_expires_at"]
    if job["secret_previous"] and expires_at and expires_at > datetime.now(timezone.utc):
        secrets.append(crypto.decrypt(job["secret_previous"]))
    return secrets


def _postpone(conn, job, delay_seconds, reason):
    delay = max(1.0, float(delay_seconds))
    conn.execute(queries.POSTPONE, (delay, job["id"], job["attempts"]))
    metrics.POSTPONES.labels(reason=reason).inc()
    log.info("event postponed", extra={"event_id": job["id"],
             "endpoint_id": job["endpoint_id"], "reason": reason,
             "retry_in_s": delay})


def _deliver(conn, job):
    endpoint_id = job["endpoint_id"]
    # Gate before spending a network attempt: an open circuit or an empty token
    # bucket reschedules the event without counting it as a delivery attempt.
    cb_ok, cb_retry = breaker.allow(endpoint_id)
    if not cb_ok:
        _postpone(conn, job, cb_retry, "circuit-open")
        return True
    rl_ok, rl_retry = ratelimit.allow(endpoint_id)
    if not rl_ok:
        _postpone(conn, job, max(rl_retry, random.uniform(0.5, 2.0)), "rate-limited")
        return True
    ok, code, error, duration_ms = send(job["url"], _signing_secrets(job), job["id"],
                                        job["payload"].encode())
    kind = classify(ok, code)
    status = next_status(ok, code, job["attempts"], job["max_attempts"])
    delay = backoff_seconds(job["attempts"]) if status == "pending" else 0
    attempt_error = None if ok else f"{kind}: {error}"
    # One transaction so the event's new state and its history row commit together.
    with conn.transaction():
        conn.execute(queries.FINISH,
                     (status, code, error, delay, job["id"], job["attempts"]))
        conn.execute(queries.INSERT_ATTEMPT,
                     (job["id"], job["attempts"], code, attempt_error, duration_ms))
    metrics.ATTEMPTS.labels(outcome=kind).inc()
    metrics.DELIVERY_DURATION_MS.observe(duration_ms)
    # Only transient outcomes move the breaker; a permanent 4xx dead-letters its
    # own event via classify() and must not trip the circuit for the endpoint.
    if kind == "delivered":
        breaker.record_success(endpoint_id)
    elif kind == "transient":
        breaker.record_failure(endpoint_id)
    log.info("delivery attempt", extra={"event_id": job["id"],
             "endpoint_id": endpoint_id, "attempt_no": job["attempts"],
             "status": status, "http": code, "duration_ms": duration_ms})


def process_batch(conn, batch_size) -> int:
    jobs = conn.execute(queries.CLAIM_BATCH, (batch_size,)).fetchall()
    for job in jobs:
        _deliver(conn, job)
    return len(jobs)


def process_one(conn) -> bool:
    return process_batch(conn, 1) > 0


def reap_expired(conn) -> int:
    reaped = conn.execute(queries.REAP).fetchall()
    for row in reaped:
        log.info("lease reaped", extra={"event_id": row["id"], "status": "dead",
                 "reason": "lease-expired-at-max"})
    return len(reaped)


def _idle_sleep():
    for _ in range(10):
        if _stop:
            return
        time.sleep(0.01)


def _wait_for_event(listen_conn, timeout):
    if _stop:
        return
    for _ in listen_conn.notifies(timeout=timeout, stop_after=1):
        break


def main():
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    metrics.start_worker_server(int(os.environ.get("WORKER_METRICS_PORT", "9001")))
    pool = db.get_pool()
    listen_conn = db.connect()
    listen_conn.execute("LISTEN events_ready")
    last_reap = 0.0
    log.info("worker started")
    while not _stop:
        try:
            with pool.connection() as conn:
                while not _stop:
                    now = time.monotonic()
                    if now - last_reap >= 1.0:
                        reap_expired(conn)
                        last_reap = now
                    if process_batch(conn, CLAIM_BATCH_SIZE) == 0:
                        _wait_for_event(listen_conn, IDLE_TIMEOUT)
        except Exception:
            if _stop:
                break
            log.exception("worker error, reconnecting")
            time.sleep(3)
    listen_conn.close()
    db.close_pool()
    log.info("worker stopped")


if __name__ == "__main__":
    main()
