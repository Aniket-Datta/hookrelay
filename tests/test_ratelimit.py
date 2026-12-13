import time

from app import ratelimit, redis_client


def test_allows_until_burst_then_denies(rds):
    assert ratelimit.allow(1, rate=1, burst=3)[0] is True
    assert ratelimit.allow(1, rate=1, burst=3)[0] is True
    assert ratelimit.allow(1, rate=1, burst=3)[0] is True
    ok, retry_after = ratelimit.allow(1, rate=1, burst=3)
    assert ok is False and retry_after > 0


def test_refills_over_time(rds):
    assert ratelimit.allow(2, rate=10, burst=1)[0] is True
    assert ratelimit.allow(2, rate=10, burst=1)[0] is False
    time.sleep(0.25)
    assert ratelimit.allow(2, rate=10, burst=1)[0] is True


def test_fail_open_when_redis_down(monkeypatch, caplog):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    redis_client._client = None
    redis_client._last_warn = float("-inf")
    with caplog.at_level("WARNING"):
        assert ratelimit.allow(3) == (True, 0.0)
    assert any("failing open" in r.message for r in caplog.records)
    redis_client._client = None


def test_fail_closed_when_redis_down(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.setattr(redis_client, "FAIL_OPEN", False)
    monkeypatch.setattr(redis_client, "DOWN_RETRY_SECONDS", 7.0)
    redis_client._client = None
    assert ratelimit.allow(3) == (False, 7.0)
    redis_client._client = None
