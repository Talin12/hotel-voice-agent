-- Dummy PMS schema: one property, inventory sold per room type per night.
-- Dates are ISO strings (YYYY-MM-DD) and timestamps are UTC ISO strings, so text order = time order.

CREATE TABLE IF NOT EXISTS room_types (
    code            TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    beds            TEXT NOT NULL,
    max_occupancy   INTEGER NOT NULL CHECK (max_occupancy > 0),
    description     TEXT NOT NULL
);

-- Physical rooms. Like real PMSs, this one sells room *types*; a room number is assigned at
-- check-in. Rooms exist so each type's sellable count comes from real stock.
CREATE TABLE IF NOT EXISTS rooms (
    number          TEXT PRIMARY KEY,
    room_type_code  TEXT NOT NULL REFERENCES room_types(code),
    floor           INTEGER NOT NULL
);

-- Availability, rates and inventory: one row per room type per night.
-- `night` is the date a night starts: a stay from the 18th to the 20th uses nights 18 and 19.
CREATE TABLE IF NOT EXISTS inventory (
    room_type_code  TEXT NOT NULL REFERENCES room_types(code),
    night           TEXT NOT NULL,
    total           INTEGER NOT NULL CHECK (total >= 0),
    booked          INTEGER NOT NULL DEFAULT 0,
    rate_cents      INTEGER NOT NULL CHECK (rate_cents > 0),
    PRIMARY KEY (room_type_code, night),
    -- The no-overbooking invariant is enforced by the database, not only by application code.
    CHECK (booked >= 0 AND booked <= total)
);

CREATE TABLE IF NOT EXISTS reservations (
    id                      INTEGER PRIMARY KEY,
    confirmation_number     TEXT NOT NULL UNIQUE,
    status                  TEXT NOT NULL CHECK (status IN ('held', 'confirmed', 'cancelled', 'expired')),
    room_type_code          TEXT NOT NULL REFERENCES room_types(code),
    check_in                TEXT NOT NULL,
    check_out               TEXT NOT NULL,
    adults                  INTEGER NOT NULL CHECK (adults >= 1),
    children                INTEGER NOT NULL DEFAULT 0 CHECK (children >= 0),
    guest_first_name        TEXT NOT NULL,
    guest_last_name         TEXT NOT NULL COLLATE NOCASE,  -- lookups by last name ignore case
    guest_phone             TEXT,
    guest_email             TEXT,
    special_requests        TEXT,
    subtotal_cents          INTEGER NOT NULL,
    tax_cents               INTEGER NOT NULL,
    total_cents             INTEGER NOT NULL,
    deposit_due_cents       INTEGER NOT NULL DEFAULT 0,
    deposit_paid_cents      INTEGER NOT NULL DEFAULT 0,
    refunded_cents          INTEGER NOT NULL DEFAULT 0,
    cancellation_fee_cents  INTEGER NOT NULL DEFAULT 0,
    hold_expires_at         TEXT,
    idempotency_key         TEXT UNIQUE,
    request_fingerprint     TEXT,
    source                  TEXT NOT NULL,
    version                 INTEGER NOT NULL DEFAULT 1,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    cancelled_at            TEXT,
    CHECK (check_out > check_in),
    CHECK (refunded_cents <= deposit_paid_cents)
);

CREATE INDEX IF NOT EXISTS idx_reservations_hold ON reservations (status, hold_expires_at);
CREATE INDEX IF NOT EXISTS idx_reservations_guest ON reservations (guest_last_name);

-- The nights each reservation holds, with the rate it was sold at. Kept after cancellation
-- for history; only 'held' and 'confirmed' reservations count against inventory.
CREATE TABLE IF NOT EXISTS reservation_nights (
    reservation_id  INTEGER NOT NULL REFERENCES reservations(id),
    night           TEXT NOT NULL,
    rate_cents      INTEGER NOT NULL,
    PRIMARY KEY (reservation_id, night)
);

-- Payment results posted against a reservation. The PMS never calls the gateway itself:
-- the agent platform charges or refunds, then records the outcome here.
CREATE TABLE IF NOT EXISTS payments (
    id                 INTEGER PRIMARY KEY,
    reservation_id     INTEGER NOT NULL REFERENCES reservations(id),
    kind               TEXT NOT NULL CHECK (kind IN ('deposit', 'refund')),
    status             TEXT NOT NULL CHECK (status IN ('succeeded', 'declined', 'failed')),
    amount_cents       INTEGER NOT NULL CHECK (amount_cents >= 0),
    gateway_reference  TEXT NOT NULL UNIQUE,
    receipt_id         TEXT,
    decline_code       TEXT,
    card_brand         TEXT,
    card_last4         TEXT,
    created_at         TEXT NOT NULL
);
