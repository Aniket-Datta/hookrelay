"""Lazy Redis connection shared by the rate limiter and circuit breaker.

The client is cached per process and built with short socket timeouts so that,
if Redis is unreachable, callers resolve quickly instead of blocking a worker.

When Redis is unreachable the rate limiter and breaker consult ``on_unavailable``.
``REDIS_FAIL_MODE`` chooses the policy: ``open`` (default) keeps delivering while
Redis is down (availability over strict limiting); ``closed`` postpones the send
for ``REDIS_DOWN_RETRY_SECONDS`` so limits/breakers are never silently bypassed.
"""

import logging
import os
import time

import redis

log = logging.getLogger("redis")

_client = None

FAIL_OPEN = os.environ.get("REDIS_FAIL_MODE", "open").strip().lower() != "closed"
DOWN_RETRY_SECONDS = float(os.environ.get("REDIS_DOWN_RETRY_SECONDS", "5"))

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
        mode = "failing open" if FAIL_OPEN else "failing closed"
        log.warning("redis unavailable, %s: %s", mode, exc)
        _last_warn = now


def on_unavailable(exc):
    warn_down(exc)
    if FAIL_OPEN:
        return True, 0.0
    return False, DOWN_RETRY_SECONDS
