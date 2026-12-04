"""All SQL in one place."""
from app.core import LEASE_SECONDS

INSERT_ENDPOINT = "INSERT INTO endpoints (url, secret) VALUES (%s, %s) RETURNING id"

INSERT_EVENT = """
INSERT INTO events (endpoint_id, idempotency_key, payload) VALUES (%s, %s, %s)
ON CONFLICT (endpoint_id, idempotency_key) DO NOTHING
RETURNING id
"""

FIND_EVENT = "SELECT id, payload FROM events WHERE endpoint_id = %s AND idempotency_key = %s"

GET_EVENT = """
SELECT id, status, attempts, last_status, last_error FROM events WHERE id = %s
"""

# SKIP LOCKED lets many workers claim different rows. For a 'delivering' row,
# next_attempt_at is the lease expiry, so work from a crashed worker is retried.
# The attempts < max_attempts guard hard-caps retries: a row that has used its
# whole budget is never re-claimed (REAP dead-letters it once the lease expires).
CLAIM = f"""
UPDATE events e
SET status = 'delivering', attempts = e.attempts + 1,
    next_attempt_at = now() + make_interval(secs => {LEASE_SECONDS})
FROM endpoints p
WHERE p.id = e.endpoint_id AND e.id = (
    SELECT id FROM events
    WHERE status IN ('pending', 'delivering') AND next_attempt_at <= now()
          AND attempts < max_attempts
    ORDER BY next_attempt_at
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
RETURNING e.id, e.payload, e.attempts, e.max_attempts, p.url, p.secret
"""

# Matching on attempts stops a slow worker from overwriting a newer claim.
FINISH = """
UPDATE events
SET status = %s, last_status = %s, last_error = %s,
    next_attempt_at = now() + make_interval(secs => %s)
WHERE id = %s AND attempts = %s AND status = 'delivering'
"""

REPLAY = """
UPDATE events SET status = 'pending', attempts = 0, next_attempt_at = now()
WHERE id = %s AND status = 'dead'
RETURNING id
"""

# Dead-letter leases abandoned by a crashed worker that already spent their
# attempt budget; CLAIM will not pick these up again, so without this they would
# stay 'delivering' forever.
REAP = """
UPDATE events
SET status = 'dead', last_error = COALESCE(last_error, 'lease expired after max attempts')
WHERE status = 'delivering' AND attempts >= max_attempts AND next_attempt_at <= now()
RETURNING id
"""

INSERT_ATTEMPT = """
INSERT INTO delivery_attempts (event_id, attempt_no, status_code, error, duration_ms)
VALUES (%s, %s, %s, %s, %s)
"""

LIST_ATTEMPTS = """
SELECT id, attempt_no, status_code, error, duration_ms, created_at
FROM delivery_attempts
WHERE event_id = %(event_id)s AND id > %(after_id)s
ORDER BY id
LIMIT %(limit)s
"""

# NULL filters fall through, so one query serves all status/endpoint combinations.
LIST_EVENTS = """
SELECT id, endpoint_id, status, attempts, last_status, last_error, created_at
FROM events
WHERE (%(status)s::text IS NULL OR status = %(status)s::text)
  AND (%(endpoint_id)s::bigint IS NULL OR endpoint_id = %(endpoint_id)s::bigint)
  AND id > %(after_id)s
ORDER BY id
LIMIT %(limit)s
"""

REPLAY_DEAD = """
UPDATE events SET status = 'pending', attempts = 0, next_attempt_at = now()
WHERE endpoint_id = %s AND status = 'dead'
RETURNING id
"""
