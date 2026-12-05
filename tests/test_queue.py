"""Queue-mechanics tests: lease exclusivity, reclaim, fence token, attempt cap.

These exercise the real SQL (app/queries.py) against a real PostgreSQL, which is
where the at-least-once / no-double-deliver guarantees actually live.
"""
from app import crypto, queries, worker


def _seed(conn, n_events=1):
    """Insert a customer, one endpoint, and ``n_events`` due events.

    Returns (customer_id, endpoint_id, [event_ids]). The endpoint secret is stored
    encrypted (as in production) because worker.process_one decrypts it before send.
    """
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


def test_skip_locked_claims_are_disjoint(conn, connect):
    # Two due rows, two workers claiming concurrently -> each gets a different row.
    _seed(conn, n_events=2)
    a = connect(autocommit=False)
    b = connect(autocommit=False)

    job_a = a.execute(queries.CLAIM).fetchone()  # locks its row until commit
    job_b = b.execute(queries.CLAIM).fetchone()  # SKIP LOCKED -> must pick the other

    assert job_a is not None and job_b is not None
    assert job_a["id"] != job_b["id"]
    a.commit()
    b.commit()


def test_skip_locked_never_double_claims_one_row(conn, connect):
    # One due row: the second concurrent claim must come back empty, never the same row.
    _seed(conn, n_events=1)
    a = connect(autocommit=False)
    b = connect(autocommit=False)

    job_a = a.execute(queries.CLAIM).fetchone()
    job_b = b.execute(queries.CLAIM).fetchone()

    assert job_a is not None
    assert job_b is None
    a.commit()
    b.commit()


def test_claim_increments_attempts_before_delivery(conn):
    # The attempt is counted at claim time, not on success -> a crash still "spends" it.
    _customer, _endpoint, (event_id,) = _seed(conn, 1)
    conn.execute(queries.CLAIM)
    row = conn.execute(
        "SELECT attempts, status FROM events WHERE id = %s", (event_id,)
    ).fetchone()
    assert row["attempts"] == 1
    assert row["status"] == "delivering"


def test_lease_reclaim_and_stale_finish_is_noop(conn):
    _customer, _endpoint, (event_id,) = _seed(conn, 1)

    first = conn.execute(queries.CLAIM).fetchone()
    assert first["id"] == event_id and first["attempts"] == 1

    # Fresh claim: still leased for 30s, so nothing is due.
    assert conn.execute(queries.CLAIM).fetchone() is None

    # Simulate a crashed worker: force the lease to expire.
    conn.execute(
        "UPDATE events SET next_attempt_at = now() - interval '1 second' WHERE id = %s",
        (event_id,),
    )
    second = conn.execute(queries.CLAIM).fetchone()
    assert second["id"] == event_id and second["attempts"] == 2

    # A stale worker finishing with the OLD attempts value is a no-op (fence token).
    stale = conn.execute(queries.FINISH, ("delivered", 200, None, 0, event_id, 1))
    assert stale.rowcount == 0
    row = conn.execute(
        "SELECT status, attempts FROM events WHERE id = %s", (event_id,)
    ).fetchone()
    assert row["status"] == "delivering" and row["attempts"] == 2

    # The current holder (attempts = 2) finishes successfully.
    current = conn.execute(queries.FINISH, ("delivered", 200, None, 0, event_id, 2))
    assert current.rowcount == 1


def test_failing_delivery_dead_letters_at_max_attempts(conn, rds, monkeypatch):
    # With delivery always failing, the event dead-letters after exactly
    # max_attempts tries and is then no longer claimable.
    monkeypatch.setattr(worker, "send", lambda *a, **k: (False, 500, "HTTP 500", 5))
    _customer, _endpoint, (event_id,) = _seed(conn, 1)
    conn.execute("UPDATE events SET max_attempts = 3 WHERE id = %s", (event_id,))

    deliveries = 0
    row = None
    for _ in range(10):
        if not worker.process_one(conn):
            break
        deliveries += 1
        row = conn.execute(
            "SELECT status, attempts FROM events WHERE id = %s", (event_id,)
        ).fetchone()
        if row["status"] == "dead":
            break
        # Make the retry due immediately (bypass the backoff wait).
        conn.execute(
            "UPDATE events SET next_attempt_at = now() WHERE id = %s AND status = 'pending'",
            (event_id,),
        )

    assert row["status"] == "dead"
    assert row["attempts"] == 3
    assert deliveries == 3


def test_crash_loop_never_exceeds_max_attempts(conn):
    # Simulate a worker that claims then crashes before FINISH, repeatedly: each
    # loop rewinds next_attempt_at to fake an expired lease. attempts must stop at
    # max_attempts, leaving an orphaned 'delivering' row for the reaper to clean up.
    _customer, _endpoint, (event_id,) = _seed(conn, 1)
    conn.execute("UPDATE events SET max_attempts = 3 WHERE id = %s", (event_id,))

    claims = 0
    for _ in range(10):
        if conn.execute(queries.CLAIM).fetchone() is None:
            break
        claims += 1
        conn.execute(
            "UPDATE events SET next_attempt_at = now() - interval '1 second' WHERE id = %s",
            (event_id,),
        )

    row = conn.execute(
        "SELECT status, attempts FROM events WHERE id = %s", (event_id,)
    ).fetchone()
    assert claims == 3 and row["attempts"] == 3
    assert row["status"] == "delivering"

    assert worker.reap_expired(conn) == 1
    row = conn.execute(
        "SELECT status, attempts, last_error FROM events WHERE id = %s", (event_id,)
    ).fetchone()
    assert row["status"] == "dead" and row["attempts"] == 3
    assert row["last_error"] == "lease expired after max attempts"


def test_replay_requeues_a_dead_event(conn):
    customer_id, _endpoint, (event_id,) = _seed(conn, 1)
    conn.execute(
        "UPDATE events SET status = 'dead', attempts = 6 WHERE id = %s", (event_id,)
    )

    assert (
        conn.execute(queries.REPLAY, (event_id, customer_id)).fetchone()["id"]
        == event_id
    )
    row = conn.execute(
        "SELECT status, attempts FROM events WHERE id = %s", (event_id,)
    ).fetchone()
    assert row["status"] == "pending" and row["attempts"] == 0


def test_replay_ignores_events_that_are_not_dead(conn):
    customer_id, _endpoint, (event_id,) = _seed(conn, 1)
    assert conn.execute(queries.REPLAY, (event_id, customer_id)).fetchone() is None


def _attempts(conn, event_id):
    return conn.execute(
        "SELECT attempt_no, status_code, error, duration_ms FROM delivery_attempts "
        "WHERE event_id = %s ORDER BY id",
        (event_id,),
    ).fetchall()


def test_attempt_history_is_recorded_per_attempt(conn, rds, monkeypatch):
    monkeypatch.setattr(worker, "send", lambda *a, **k: (False, 500, "HTTP 500", 7))
    _customer, _endpoint, (event_id,) = _seed(conn, 1)
    conn.execute("UPDATE events SET max_attempts = 3 WHERE id = %s", (event_id,))

    for _ in range(3):
        worker.process_one(conn)
        conn.execute(
            "UPDATE events SET next_attempt_at = now() WHERE id = %s AND status = 'pending'",
            (event_id,),
        )

    rows = _attempts(conn, event_id)
    assert [r["attempt_no"] for r in rows] == [1, 2, 3]
    assert all(r["status_code"] == 500 for r in rows)
    assert all(r["error"] == "transient: HTTP 500" for r in rows)
    assert all(r["duration_ms"] == 7 for r in rows)


def test_permanent_failure_dead_letters_on_first_attempt(conn, rds, monkeypatch):
    monkeypatch.setattr(worker, "send", lambda *a, **k: (False, 404, "HTTP 404", 3))
    _customer, _endpoint, (event_id,) = _seed(conn, 1)

    worker.process_one(conn)

    row = conn.execute(
        "SELECT status, attempts FROM events WHERE id = %s", (event_id,)
    ).fetchone()
    assert row["status"] == "dead" and row["attempts"] == 1
    history = _attempts(conn, event_id)
    assert len(history) == 1 and history[0]["error"] == "permanent: HTTP 404"


def test_replay_keeps_attempt_history(conn, rds, monkeypatch):
    monkeypatch.setattr(worker, "send", lambda *a, **k: (False, 404, "HTTP 404", 3))
    customer_id, _endpoint, (event_id,) = _seed(conn, 1)
    worker.process_one(conn)
    assert len(_attempts(conn, event_id)) == 1

    conn.execute(queries.REPLAY, (event_id, customer_id))

    assert len(_attempts(conn, event_id)) == 1


def _seed_endpoint(conn, customer_id, url, n_events):
    endpoint_id = conn.execute(
        queries.INSERT_ENDPOINT, (customer_id, url, crypto.encrypt("secret"))
    ).fetchone()["id"]
    ids = []
    for i in range(n_events):
        row = conn.execute(
            queries.INSERT_EVENT, (endpoint_id, f"{url}-k{i}", "{}")
        ).fetchone()
        ids.append(row["id"])
    return endpoint_id, ids


def test_rate_limited_event_is_postponed_without_consuming_attempt(conn, rds, monkeypatch):
    # A full bucket postpones the event: it stays pending, keeps attempts at 0,
    # becomes due later, and send() is never called.
    monkeypatch.setattr(worker.breaker, "allow", lambda eid: (True, 0.0))
    monkeypatch.setattr(worker.ratelimit, "allow", lambda eid: (False, 0.5))
    called = []
    monkeypatch.setattr(worker, "send", lambda *a, **k: called.append(a) or (True, 200, None, 1))
    _customer, _endpoint, (event_id,) = _seed(conn, 1)

    assert worker.process_one(conn) is True
    row = conn.execute(
        "SELECT status, attempts, next_attempt_at > now() AS later FROM events WHERE id = %s",
        (event_id,),
    ).fetchone()
    assert row["status"] == "pending" and row["attempts"] == 0 and row["later"]
    assert called == []


def test_circuit_open_event_is_postponed(conn, rds, monkeypatch):
    monkeypatch.setattr(worker.breaker, "allow", lambda eid: (False, 30.0))
    called = []
    monkeypatch.setattr(worker, "send", lambda *a, **k: called.append(a) or (True, 200, None, 1))
    _customer, _endpoint, (event_id,) = _seed(conn, 1)

    assert worker.process_one(conn) is True
    row = conn.execute(
        "SELECT status, attempts FROM events WHERE id = %s", (event_id,)
    ).fetchone()
    assert row["status"] == "pending" and row["attempts"] == 0
    assert called == []


def test_transient_failure_records_breaker_failure(conn, rds, monkeypatch):
    monkeypatch.setattr(worker.breaker, "allow", lambda eid: (True, 0.0))
    monkeypatch.setattr(worker.ratelimit, "allow", lambda eid: (True, 0.0))
    monkeypatch.setattr(worker, "send", lambda *a, **k: (False, 500, "HTTP 500", 1))
    recorded = []
    monkeypatch.setattr(worker.breaker, "record_failure", lambda eid: recorded.append(eid))
    monkeypatch.setattr(worker.breaker, "record_success", lambda eid: recorded.append(("ok", eid)))
    _customer, endpoint_id, (event_id,) = _seed(conn, 1)

    worker.process_one(conn)
    assert recorded == [endpoint_id]


def test_permanent_failure_does_not_touch_breaker(conn, rds, monkeypatch):
    monkeypatch.setattr(worker.breaker, "allow", lambda eid: (True, 0.0))
    monkeypatch.setattr(worker.ratelimit, "allow", lambda eid: (True, 0.0))
    monkeypatch.setattr(worker, "send", lambda *a, **k: (False, 404, "HTTP 404", 1))
    touched = []
    monkeypatch.setattr(worker.breaker, "record_failure", lambda eid: touched.append(("fail", eid)))
    monkeypatch.setattr(worker.breaker, "record_success", lambda eid: touched.append(("ok", eid)))
    _customer, _endpoint, (event_id,) = _seed(conn, 1)

    worker.process_one(conn)
    assert touched == []
    row = conn.execute("SELECT status FROM events WHERE id = %s", (event_id,)).fetchone()
    assert row["status"] == "dead"


def test_success_records_breaker_success(conn, rds, monkeypatch):
    monkeypatch.setattr(worker.breaker, "allow", lambda eid: (True, 0.0))
    monkeypatch.setattr(worker.ratelimit, "allow", lambda eid: (True, 0.0))
    monkeypatch.setattr(worker, "send", lambda *a, **k: (True, 200, None, 1))
    recorded = []
    monkeypatch.setattr(worker.breaker, "record_success", lambda eid: recorded.append(eid))
    _customer, endpoint_id, (event_id,) = _seed(conn, 1)

    worker.process_one(conn)
    assert recorded == [endpoint_id]


def test_broken_endpoint_does_not_starve_healthy_one(conn, rds, monkeypatch):
    # Headline Done-when: with a real breaker, a broken endpoint trips open after
    # a couple of failures and its events get postponed, while the healthy
    # endpoint keeps delivering every one of its events.
    monkeypatch.setattr(worker.breaker, "FAIL_THRESHOLD", 2)
    monkeypatch.setattr(worker.breaker, "COOLDOWN_SECONDS", 60.0)
    customer_id, broken_id, broken_events = _seed(conn, 0)
    broken_id, _ = _seed_endpoint(conn, customer_id, "https://broken.example/hook", 5)
    healthy_id, healthy_events = _seed_endpoint(conn, customer_id, "https://healthy.example/hook", 5)

    def fake_send(url, *a, **k):
        if "broken" in url:
            return (False, 500, "HTTP 500", 1)
        return (True, 200, None, 1)

    monkeypatch.setattr(worker, "send", fake_send)

    for _ in range(100):
        if not worker.process_one(conn):
            break
        conn.execute(
            "UPDATE events SET next_attempt_at = now() "
            "WHERE status = 'pending' AND endpoint_id = %s",
            (healthy_id,),
        )

    healthy_rows = conn.execute(
        "SELECT status FROM events WHERE endpoint_id = %s", (healthy_id,)
    ).fetchall()
    assert all(r["status"] == "delivered" for r in healthy_rows)
    assert worker.breaker.allow(broken_id)[0] is False
