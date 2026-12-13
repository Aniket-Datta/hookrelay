"""Load-test correctness + performance audit.

Run inside the api container (it already has psycopg and network access to the
receiver), piping this file over stdin:

    Get-Content load/audit.py | docker compose exec -T api python -

The database is the source of truth for what was accepted; the receiver's
/received endpoint is the source of truth for what was actually delivered.
"""
import json
import os
import urllib.request

import psycopg

RECEIVER_URL = os.environ.get("LOAD_RECEIVER_URL", "http://receiver:9000")


def _received():
    with urllib.request.urlopen(f"{RECEIVER_URL}/received", timeout=10) as resp:
        return json.loads(resp.read())


def main():
    conn = psycopg.connect(os.environ["DATABASE_URL"], row_factory=psycopg.rows.dict_row)
    with conn:
        counts = {
            row["status"]: row["n"]
            for row in conn.execute(
                "SELECT status, count(*) AS n FROM events GROUP BY status"
            )
        }
        total = sum(counts.values())
        delivered = counts.get("delivered", 0)
        dead = counts.get("dead", 0)

        # Throughput and delivery delay come only from successfully delivered
        # events: the delay is the gap between accept time and the winning
        # (2xx) attempt time.
        perf = conn.execute(
            """
            SELECT
                EXTRACT(EPOCH FROM percentile_cont(0.5) WITHIN GROUP (
                    ORDER BY d.created_at - e.created_at)) AS p50,
                EXTRACT(EPOCH FROM percentile_cont(0.95) WITHIN GROUP (
                    ORDER BY d.created_at - e.created_at)) AS p95,
                EXTRACT(EPOCH FROM max(d.created_at) - min(e.created_at)) AS window_s,
                count(*) AS n
            FROM events e
            JOIN delivery_attempts d ON d.event_id = e.id
            WHERE e.status = 'delivered'
              AND d.status_code BETWEEN 200 AND 299
            """
        ).fetchone()

        # Any accepted event that neither reached the receiver nor dead-lettered
        # is lost. At FAIL_RATE=0 this must be 0.
        delivered_ids = {
            row["id"]
            for row in conn.execute(
                "SELECT id FROM events WHERE status = 'delivered'"
            )
        }

    received = _received()
    received_total = sum(received.values())
    duplicates = sum(c - 1 for c in received.values() if c > 1)
    received_ids = set(received.keys())
    lost = sum(1 for eid in delivered_ids if str(eid) not in received_ids)

    window_s = float(perf["window_s"]) if perf and perf["window_s"] else 0.0
    throughput = (delivered / window_s) if window_s > 0 else 0.0

    summary = {
        "total_events": total,
        "by_status": counts,
        "delivered": delivered,
        "dead": dead,
        "received_total": received_total,
        "duplicates": duplicates,
        "lost": lost,
        "throughput_per_s": round(throughput, 1),
        "window_s": round(window_s, 2),
        "p50_delay_s": round(float(perf["p50"]), 3) if perf and perf["p50"] else None,
        "p95_delay_s": round(float(perf["p95"]), 3) if perf and perf["p95"] else None,
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
