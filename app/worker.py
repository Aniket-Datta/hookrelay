import logging
import random
import time
from datetime import datetime, timezone

from app import breaker, crypto, db, queries, ratelimit
from app.core import backoff_seconds, classify, next_status
from app.sender import send

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("worker")


def _signing_secrets(job) -> list:
    secrets = [crypto.decrypt(job["secret_current"])]
    expires_at = job["secret_expires_at"]
    if job["secret_previous"] and expires_at and expires_at > datetime.now(timezone.utc):
        secrets.append(crypto.decrypt(job["secret_previous"]))
    return secrets


def _postpone(conn, job, delay_seconds, reason):
    delay = max(1.0, float(delay_seconds))
    conn.execute(queries.POSTPONE, (delay, job["id"], job["attempts"]))
    log.info("event=%s endpoint=%s postponed=%s retry_in_s=%s",
             job["id"], job["endpoint_id"], reason, delay)


def process_one(conn) -> bool:
    job = conn.execute(queries.CLAIM).fetchone()
    if not job:
        return False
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
    # Only transient outcomes move the breaker; a permanent 4xx dead-letters its
    # own event via classify() and must not trip the circuit for the endpoint.
    if kind == "delivered":
        breaker.record_success(endpoint_id)
    elif kind == "transient":
        breaker.record_failure(endpoint_id)
    log.info("event=%s attempt=%s result=%s http=%s duration_ms=%s",
             job["id"], job["attempts"], status, code, duration_ms)
    return True


def reap_expired(conn) -> int:
    reaped = conn.execute(queries.REAP).fetchall()
    for row in reaped:
        log.info("event=%s reaped=dead reason=lease-expired-at-max", row["id"])
    return len(reaped)


def main():
    last_reap = 0.0
    while True:
        try:
            with db.connect() as conn:
                while True:
                    now = time.monotonic()
                    if now - last_reap >= 1.0:
                        reap_expired(conn)
                        last_reap = now
                    if not process_one(conn):
                        time.sleep(1)
        except Exception:
            log.exception("worker error, reconnecting")
            time.sleep(3)


if __name__ == "__main__":
    main()
