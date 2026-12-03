from app.core import backoff_seconds, next_status, sign, verify


def test_signature_roundtrip():
    sig = sign("s", 1000, b"{}")
    assert verify("s", 1000, b"{}", sig, now=1000)


def test_tampered_or_old_signature_rejected():
    sig = sign("s", 1000, b"{}")
    assert not verify("s", 1000, b"{1}", sig, now=1000)
    assert not verify("s", 1000, b"{}", sig, now=2000)


def test_backoff_grows_and_is_capped():
    assert [backoff_seconds(n, lambda: 1) for n in (1, 2, 3)] == [2, 4, 8]
    assert backoff_seconds(50, lambda: 1) == 300


def test_status_transitions():
    assert next_status(True, 1, 6) == "delivered"
    assert next_status(False, 1, 6) == "pending"
    assert next_status(False, 6, 6) == "dead"
