"""Per-endpoint token-bucket rate limiter backed by an atomic Redis Lua script.

The whole read-refill-consume cycle runs inside Redis so concurrent workers
cannot race. If Redis is down we fail open (allow the send) and warn.
"""

import math
import os
import time

import redis

from app import redis_client

RATE = float(os.environ.get("RATE_LIMIT_RPS", "50"))
BURST = float(os.environ.get("RATE_LIMIT_BURST", "100"))

# KEYS[1] bucket key; ARGV rate, burst, now_ms, requested.
# Lazily refills by elapsed time, caps at burst, consumes on success,
# otherwise returns how long until enough tokens exist.
_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local requested = tonumber(ARGV[4])

local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil then
    tokens = burst
    ts = now
end

local elapsed = math.max(0, now - ts) / 1000.0
tokens = math.min(burst, tokens + elapsed * rate)

local allowed = 0
local retry_after_ms = 0
if tokens >= requested then
    tokens = tokens - requested
    allowed = 1
else
    local deficit = requested - tokens
    retry_after_ms = math.ceil((deficit / rate) * 1000)
end

redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, math.ceil(burst / rate) + 1)
return {allowed, retry_after_ms}
"""

_script = None


def _get_script(client):
    global _script
    if _script is None:
        _script = client.register_script(_LUA)
    return _script


def allow(endpoint_id, rate=None, burst=None):
    """Return (allowed, retry_after_seconds). Fails open if Redis is down."""
    rate = RATE if rate is None else float(rate)
    burst = BURST if burst is None else float(burst)
    key = f"rl:{endpoint_id}"
    now_ms = int(time.time() * 1000)
    try:
        client = redis_client.get_client()
        allowed, retry_after_ms = _get_script(client)(
            keys=[key], args=[rate, burst, now_ms, 1], client=client
        )
        return bool(allowed), float(retry_after_ms) / 1000.0
    except redis.RedisError as exc:
        redis_client.warn_down(exc)
        return True, 0.0
