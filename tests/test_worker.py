import time

from app import worker


def test_request_stop_sets_flag():
    worker._stop = False
    try:
        worker._request_stop(15, None)
        assert worker._stop is True
    finally:
        worker._stop = False


def test_idle_sleep_returns_promptly_when_stopping():
    worker._stop = True
    try:
        started = time.monotonic()
        worker._idle_sleep()
        assert time.monotonic() - started < 0.5
    finally:
        worker._stop = False
