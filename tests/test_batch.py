"""Batch-claim and LISTEN/NOTIFY tests.

These cover the scaling additions: ``queries.CLAIM_BATCH`` / ``worker.process_batch``
lease up to N due rows per round trip (still disjoint across workers via SKIP
LOCKED), and the ``events_notify_insert`` trigger wakes idle workers on insert.
"""
from app import crypto, queries, worker


def _seed(conn, n_events=1):
    """Insert a customer, one endpoint, and ``n_events`` due events."""
    customer_id = conn.execute(
        queries.INSERT_CUSTOMER, ("acme", crypto.hash_key(crypto.mint_token()))
    ).fetchone()["id"]
    endpoint_id = conn.execute(
        queries.INSERT_ENDPOINT,
        (customer_id, "https://example.com/hook", crypto.encrypt("secret")),
    ).fetchone()["id"]
    ids = []
    for i in range(n_events):
        row = conn.execute(queries.INSERT_EVENT, (endpoint_id, f"k{i}", "{}")).fetchone()
        ids.append(row["id"])
    return customer_id, endpoint_id, ids


def _counts(conn):
    rows = conn.execute(
        "SELECT status, count(*) AS c FROM events GROUP BY status"
    ).fetchall()
    return {r["status"]: r["c"] for r in rows}


def test_process_batch_claims_up_to_batch_size(conn, rds, monkeypatch):
    # A batch of 3 against 5 due rows delivers exactly 3; the rest stay pending
    # and drain on the next calls, with an empty queue returning 0.
    monkeypatch.setattr(worker.breaker, "allow", lambda eid: (True, 0.0))
    monkeypatch.setattr(worker.ratelimit, "allow", lambda eid: (True, 0.0))
    monkeypatch.setattr(worker.breaker, "record_success", lambda eid: None)
    monkeypatch.setattr(worker, "send", lambda *a, **k: (True, 200, None, 1))
    _seed(conn, n_events=5)

    assert worker.process_batch(conn, 3) == 3
    counts = _counts(conn)
    assert counts.get("delivered") == 3 and counts.get("pending") == 2

    assert worker.process_batch(conn, 10) == 2
    assert worker.process_batch(conn, 10) == 0
    assert _counts(conn).get("delivered") == 5


def test_batch_claims_are_disjoint_across_workers(conn, connect):
    # Four due rows: the first worker leases 3 (held under its open transaction),
    # so a concurrent batch claim SKIP-LOCKs past them and gets only the 1 left.
    _seed(conn, n_events=4)
    a = connect(autocommit=False)
    b = connect(autocommit=False)

    jobs_a = a.execute(queries.CLAIM_BATCH, (3,)).fetchall()
    jobs_b = b.execute(queries.CLAIM_BATCH, (3,)).fetchall()
    ids_a = {j["id"] for j in jobs_a}
    ids_b = {j["id"] for j in jobs_b}

    assert len(ids_a) == 3
    assert len(ids_b) == 1
    assert ids_a.isdisjoint(ids_b)
    a.commit()
    b.commit()


def test_batch_claim_sets_fence_token(conn):
    # Batch claim increments attempts (the fence); a FINISH with a stale attempts
    # value is a no-op, only the current holder's value applies.
    _customer, _endpoint, (event_id,) = _seed(conn, 1)

    jobs = conn.execute(queries.CLAIM_BATCH, (10,)).fetchall()
    assert len(jobs) == 1 and jobs[0]["attempts"] == 1

    stale = conn.execute(queries.FINISH, ("delivered", 200, None, 0, event_id, 0))
    assert stale.rowcount == 0

    current = conn.execute(queries.FINISH, ("delivered", 200, None, 0, event_id, 1))
    assert current.rowcount == 1


def test_notify_trigger_exists(conn):
    row = conn.execute(
        "SELECT 1 AS ok FROM pg_trigger WHERE tgname = 'events_notify_insert'"
    ).fetchone()
    assert row is not None and row["ok"] == 1


def test_insert_fires_events_ready_notify(conn, connect):
    # The AFTER INSERT trigger is what lets an idle worker wake on new work
    # instead of polling: inserting an event must deliver an events_ready notify.
    listener = connect(autocommit=True)
    listener.execute("LISTEN events_ready")

    _seed(conn, n_events=1)

    received = []
    for note in listener.notifies(timeout=5, stop_after=1):
        received.append(note)
    assert len(received) == 1
    assert received[0].channel == "events_ready"
