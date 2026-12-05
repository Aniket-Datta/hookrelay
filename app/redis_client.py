"""Lazy Redis connection shared by the rate limiter and circuit breaker.

The client is cached per process and built with short socket timeouts so that,
if Redis is unreachable, callers fail open quickly instead of blocking a worker.
"""

import logging
import os
import time

import redis

log = logging.getLogger("redis")

_client = None

# Throttle the "Redis down" warning so a sustained outage does not flood logs.
# -inf guarantees the very first failure always warns.
_WARN_EVERY_SECONDS = 10.0
_last_warn = float("-inf")


def get_client():
    global _client
    if _client is None:
        _client = redis.Redis.from_url(
            os.environ.get("REDIS_URL", "redis://redis:6379/0"),
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
        )
    return _client


def warn_down(exc):
    global _last_warn
    now = time.monotonic()
    if now - _last_warn >= _WARN_EVERY_SECONDS:
        log.warning("redis unavailable, failing open: %s", exc)
        _last_warn = now
