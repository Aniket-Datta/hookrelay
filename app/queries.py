"""All SQL in one place."""
from app.core import LEASE_SECONDS, ROTATION_GRACE_SECONDS

INSERT_CUSTOMER = "INSERT INTO customers (name, api_key_hash) VALUES (%s, %s) RETURNING id"

GET_CUSTOMER_BY_KEY_HASH = "SELECT id FROM customers WHERE api_key_hash = %s"

INSERT_ENDPOINT = """
INSERT INTO endpoints (customer_id, url, secret_current) VALUES (%s, %s, %s)
RETURNING id
"""

GET_ENDPOINT_FOR_CUSTOMER = "SELECT id FROM endpoints WHERE id = %s AND customer_id = %s"

# Move the live secret into the previous slot and install a new one, keeping the
# old secret valid until the grace window ends so delivery never signs with a gap.
ROTATE_SECRET = f"""
UPDATE endpoints
SET secret_previous = secret_current,
    secret_current = %s,
    secret_expires_at = now() + make_interval(secs => {ROTATION_GRACE_SECONDS})
WHERE id = %s AND customer_id = %s
RETURNING id
"""

INSERT_EVENT = """
INSERT INTO events (endpoint_id, idempotency_key, payload) VALUES (%s, %s, %s)
ON CONFLICT (endpoint_id, idempotency_key) DO NOTHING
RETURNING id
"""

FIND_EVENT = "SELECT id, payload FROM events WHERE endpoint_id = %s AND idempotency_key = %s"

# Joined to endpoints so an event is only visible to the customer that owns it.
GET_EVENT = """
SELECT e.id, e.status, e.attempts, e.last_status, e.last_error
FROM events e JOIN endpoints p ON p.id = e.endpoint_id
WHERE e.id = %s AND p.customer_id = %s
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
RETURNING e.id, e.endpoint_id, e.payload, e.attempts, e.max_attempts, p.url,
          p.secret_current, p.secret_previous, p.secret_expires_at
"""

# Batch variant of CLAIM: one round trip leases up to %s due rows instead of one,
# cutting per-event claim overhead under load. SKIP LOCKED still keeps workers off
# each other's rows, so a batch of N is split across whichever workers get there.
CLAIM_BATCH = f"""
UPDATE events e
SET status = 'delivering', attempts = e.attempts + 1,
    next_attempt_at = now() + make_interval(secs => {LEASE_SECONDS})
FROM endpoints p
WHERE p.id = e.endpoint_id AND e.id IN (
    SELECT id FROM events
    WHERE status IN ('pending', 'delivering') AND next_attempt_at <= now()
          AND attempts < max_attempts
    ORDER BY next_attempt_at
    FOR UPDATE SKIP LOCKED
    LIMIT %s
)
RETURNING e.id, e.endpoint_id, e.payload, e.attempts, e.max_attempts, p.url,
          p.secret_current, p.secret_previous, p.secret_expires_at
"""

# Undo the claim's speculative attempt increment: a rate-limit/open-circuit
# postpone is not a delivery attempt. Fence on attempts so a stale worker that
# lost its lease cannot rewind a newer claim.
POSTPONE = """
UPDATE events
SET status = 'pending', attempts = attempts - 1,
    next_attempt_at = now() + make_interval(secs => %s)
WHERE id = %s AND attempts = %s AND status = 'delivering'
"""

# Matching on attempts stops a slow worker from overwriting a newer claim.
FINISH = """
UPDATE events
SET status = %s, last_status = %s, last_error = %s,
    next_attempt_at = now() + make_interval(secs => %s)
WHERE id = %s AND attempts = %s AND status = 'delivering'
"""

REPLAY = """
UPDATE events e SET status = 'pending', attempts = 0, next_attempt_at = now()
FROM endpoints p
WHERE p.id = e.endpoint_id AND e.id = %s AND p.customer_id = %s AND e.status = 'dead'
RETURNING e.id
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
SELECT e.id, e.endpoint_id, e.status, e.attempts, e.last_status, e.last_error, e.created_at
FROM events e JOIN endpoints p ON p.id = e.endpoint_id
WHERE p.customer_id = %(customer_id)s
  AND (%(status)s::text IS NULL OR e.status = %(status)s::text)
  AND (%(endpoint_id)s::bigint IS NULL OR e.endpoint_id = %(endpoint_id)s::bigint)
  AND e.id > %(after_id)s
ORDER BY e.id
LIMIT %(limit)s
"""

REPLAY_DEAD = """
UPDATE events e SET status = 'pending', attempts = 0, next_attempt_at = now()
FROM endpoints p
WHERE p.id = e.endpoint_id AND e.endpoint_id = %s AND p.customer_id = %s AND e.status = 'dead'
RETURNING e.id
"""

COUNT_EVENTS_BY_STATUS = "SELECT status, count(*) AS n FROM events GROUP BY status"

OLDEST_PENDING_AGE = """
SELECT EXTRACT(EPOCH FROM now() - min(created_at)) AS age
FROM events WHERE status IN ('pending', 'delivering')
"""
