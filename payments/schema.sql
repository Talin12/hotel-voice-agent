-- Mock payment gateway. Card numbers are never stored: a token keeps brand, last four digits,
-- expiry, and which scripted outcome its sandbox card triggers.

CREATE TABLE IF NOT EXISTS tokens (
    id          TEXT PRIMARY KEY,
    brand       TEXT NOT NULL,
    last4       TEXT NOT NULL,
    exp_month   INTEGER NOT NULL,
    exp_year    INTEGER NOT NULL,
    outcome     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS charges (
    id                   TEXT PRIMARY KEY,
    idempotency_key      TEXT NOT NULL UNIQUE,  -- one charge per key, ever
    request_fingerprint  TEXT NOT NULL,
    token_id             TEXT NOT NULL REFERENCES tokens(id),
    amount_cents         INTEGER NOT NULL CHECK (amount_cents > 0),
    currency             TEXT NOT NULL,
    description          TEXT,
    reference            TEXT,
    status               TEXT NOT NULL CHECK (status IN ('processing', 'succeeded', 'declined')),
    decline_code         TEXT,
    receipt_id           TEXT,
    refunded_cents       INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    CHECK (refunded_cents >= 0 AND refunded_cents <= amount_cents)
);

CREATE TABLE IF NOT EXISTS refunds (
    id                   TEXT PRIMARY KEY,
    idempotency_key      TEXT NOT NULL UNIQUE,
    request_fingerprint  TEXT NOT NULL,
    charge_id            TEXT NOT NULL REFERENCES charges(id),
    amount_cents         INTEGER NOT NULL CHECK (amount_cents > 0),
    status               TEXT NOT NULL CHECK (status = 'succeeded'),
    receipt_id           TEXT NOT NULL,
    reason               TEXT,
    created_at           TEXT NOT NULL
);

-- At most one forced outcome, consumed by the next charge ("simulate a failure on demand").
CREATE TABLE IF NOT EXISTS next_charge (
    id             INTEGER PRIMARY KEY CHECK (id = 1),
    outcome        TEXT NOT NULL,
    delay_seconds  REAL
);
