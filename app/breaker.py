"""Per-endpoint circuit breaker backed by atomic Redis Lua scripts.

State lives in a Redis hash cb:{endpoint_id} so that, across many workers, the
half-open state admits exactly one probe. Only transient failures trip it; a
permanent 4xx dead-letters its single event without opening the circuit.
If Redis is down the outcome follows REDIS_FAIL_MODE (see redis_client).
"""

import os
import time

import redis

from app import redis_client

FAIL_THRESHOLD = int(os.environ.get("CB_FAIL_THRESHOLD", "5"))
COOLDOWN_SECONDS = float(os.environ.get("CB_COOLDOWN_SECONDS", "30"))

# ARGV now_ms, cooldown_ms. Grants the first probe after cooldown by moving to
# half-open; any further caller is denied until that probe reports back.
_ALLOW_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local cooldown = tonumber(ARGV[2])

local data = redis.call('HMGET', key, 'state', 'opened_at')
local state = data[1]
local opened_at = tonumber(data[2])

if state == false or state == nil or state == 'closed' then
    return {1, 0}
end
if state == 'open' then
    local elapsed = now - opened_at
    if elapsed >= cooldown then
        redis.call('HSET', key, 'state', 'half-open')
        return {1, 0}
    end
    return {0, cooldown - elapsed}
end
if state == 'half-open' then
    return {0, cooldown}
end
return {1, 0}
"""

# ARGV now_ms, threshold. A failure during half-open re-opens immediately;
# otherwise count consecutive failures and open once the threshold is reached.
_FAIL_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local threshold = tonumber(ARGV[2])

local state = redis.call('HGET', key, 'state')
if state == 'half-open' then
    redis.call('HSET', key, 'state', 'open', 'opened_at', now, 'failures', 0)
    redis.call('EXPIRE', key, 3600)
    return 'open'
end

local failures = redis.call('HINCRBY', key, 'failures', 1)
if failures >= threshold then
    redis.call('HSET', key, 'state', 'open', 'opened_at', now)
    redis.call('EXPIRE', key, 3600)
end
redis.call('EXPIRE', key, 3600)
return redis.call('HGET', key, 'state')
"""

# Success clears everything; an absent key is a pristine closed circuit.
_SUCCESS_LUA = """
redis.call('DEL', KEYS[1])
return 1
"""

_allow_script = None
_fail_script = None
_success_script = None


def _key(endpoint_id):
    return f"cb:{endpoint_id}"


def allow(endpoint_id):
    """Return (allowed, retry_after_seconds). Fail policy follows REDIS_FAIL_MODE."""
    global _allow_script
    now_ms = int(time.time() * 1000)
    try:
        client = redis_client.get_client()
        if _allow_script is None:
            _allow_script = client.register_script(_ALLOW_LUA)
        allowed, retry_after_ms = _allow_script(
            keys=[_key(endpoint_id)],
            args=[now_ms, int(COOLDOWN_SECONDS * 1000)],
            client=client,
        )
        return bool(allowed), float(retry_after_ms) / 1000.0
    except redis.RedisError as exc:
        return redis_client.on_unavailable(exc)


def record_failure(endpoint_id):
    global _fail_script
    now_ms = int(time.time() * 1000)
    try:
        client = redis_client.get_client()
        if _fail_script is None:
            _fail_script = client.register_script(_FAIL_LUA)
        _fail_script(
            keys=[_key(endpoint_id)], args=[now_ms, FAIL_THRESHOLD], client=client
        )
    except redis.RedisError as exc:
        redis_client.warn_down(exc)


def record_success(endpoint_id):
    global _success_script
    try:
        client = redis_client.get_client()
        if _success_script is None:
            _success_script = client.register_script(_SUCCESS_LUA)
        _success_script(keys=[_key(endpoint_id)], client=client)
    except redis.RedisError as exc:
        redis_client.warn_down(exc)
