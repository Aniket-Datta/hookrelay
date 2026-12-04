import logging
import time

from app import db, queries
from app.core import backoff_seconds, next_status
from app.sender import send

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("worker")


def process_one(conn) -> bool:
    job = conn.execute(queries.CLAIM).fetchone()
    if not job:
        return False
    ok, code, error = send(job["url"], job["secret"], job["id"],
                           job["payload"].encode())
    status = next_status(ok, job["attempts"], job["max_attempts"])
    delay = backoff_seconds(job["attempts"]) if status == "pending" else 0
    conn.execute(queries.FINISH,
                 (status, code, error, delay, job["id"], job["attempts"]))
    log.info("event=%s attempt=%s result=%s http=%s",
             job["id"], job["attempts"], status, code)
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
