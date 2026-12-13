import time

from app import breaker, redis_client


def test_opens_after_threshold(rds, monkeypatch):
    monkeypatch.setattr(breaker, "FAIL_THRESHOLD", 3)
    for _ in range(3):
        breaker.record_failure(1)
    ok, retry_after = breaker.allow(1)
    assert ok is False and retry_after > 0


def test_half_open_single_probe_then_close_on_success(rds, monkeypatch):
    monkeypatch.setattr(breaker, "FAIL_THRESHOLD", 2)
    monkeypatch.setattr(breaker, "COOLDOWN_SECONDS", 0.2)
    breaker.record_failure(1)
    breaker.record_failure(1)
    assert breaker.allow(1)[0] is False
    time.sleep(0.25)
    assert breaker.allow(1)[0] is True
    assert breaker.allow(1)[0] is False
    breaker.record_success(1)
    assert breaker.allow(1)[0] is True


def test_half_open_failure_reopens(rds, monkeypatch):
    monkeypatch.setattr(breaker, "FAIL_THRESHOLD", 2)
    monkeypatch.setattr(breaker, "COOLDOWN_SECONDS", 0.2)
    breaker.record_failure(1)
    breaker.record_failure(1)
    time.sleep(0.25)
    assert breaker.allow(1)[0] is True
    breaker.record_failure(1)
    assert breaker.allow(1)[0] is False


def test_fail_open_when_redis_down(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    redis_client._client = None
    assert breaker.allow(9) == (True, 0.0)
    breaker.record_failure(9)
    breaker.record_success(9)
    redis_client._client = None


def test_fail_closed_when_redis_down(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.setattr(redis_client, "FAIL_OPEN", False)
    monkeypatch.setattr(redis_client, "DOWN_RETRY_SECONDS", 7.0)
    redis_client._client = None
    assert breaker.allow(9) == (False, 7.0)
    redis_client._client = None
