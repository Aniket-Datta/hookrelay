CREATE TABLE IF NOT EXISTS customers (
    id           BIGSERIAL PRIMARY KEY,
    name         TEXT NOT NULL,
    -- API keys are stored only as a SHA-256 hash; the plaintext is shown once at mint.
    api_key_hash TEXT NOT NULL UNIQUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS endpoints (
    id                BIGSERIAL PRIMARY KEY,
    customer_id       BIGINT NOT NULL REFERENCES customers(id),
    url               TEXT NOT NULL,
    -- Signing secrets are Fernet-encrypted at rest. secret_previous stays valid
    -- until secret_expires_at so a rotation can overlap both secrets briefly.
    secret_current    TEXT NOT NULL,
    secret_previous   TEXT,
    secret_expires_at TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS events (
    id              BIGSERIAL PRIMARY KEY,
    endpoint_id     BIGINT NOT NULL REFERENCES endpoints(id),
    idempotency_key TEXT NOT NULL,
    payload         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'delivering', 'delivered', 'dead')),
    attempts        INT NOT NULL DEFAULT 0,
    max_attempts    INT NOT NULL DEFAULT 6,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_status     INT,
    last_error      TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (endpoint_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS events_due ON events (next_attempt_at)
    WHERE status IN ('pending', 'delivering');

-- Append-only: replay adds rows, never rewrites them, so history survives.
CREATE TABLE IF NOT EXISTS delivery_attempts (
    id          BIGSERIAL PRIMARY KEY,
    event_id    BIGINT NOT NULL REFERENCES events(id),
    attempt_no  INT NOT NULL,
    status_code INT,
    error       TEXT,
    duration_ms INT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS delivery_attempts_event
    ON delivery_attempts (event_id, id);
