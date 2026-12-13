# The Juniper House: a hotel voice agent with its own PMS and payment gateway

A voice AI front-desk agent for a fictional 20-room boutique hotel, backed by a dummy property
management system (PMS) and a mock payment gateway, all built here.

> **Status:** checkpoint 3 of 5. The PMS, the payment gateway and the knowledge base are complete
> and tested. The agent and the full write-up follow.

## Quickstart (services)

Requires Python 3.11+. No API keys are needed for anything in this section.

```bash
make setup        # virtualenv + dependencies
make test         # 62 tests, including the booking races and payment failures
make race         # 20 callers, 1 room, 4 server processes, over HTTP
make seed         # fresh demo data: 30 nights of inventory, demo reservations, empty payments ledger
make up           # PMS on http://localhost:8001 and payments on http://localhost:8002 (docs at /docs)
```

`make seed` prints the demo reservations (fixed confirmation numbers) and a grid of rooms free
per night, so you know which dates to try.

## The PMS

### What it models

* **One property, 20 rooms, 4 room types**: Courtyard Queen (8), Garden King (6), Double Queen (4),
  Juniper Suite (2). Room types, rooms, rates and rules live in [`pms/hotel.yaml`](pms/hotel.yaml).
* **It sells room types, not room numbers.** Real PMSs work this way: a guest books "a Garden
  King" and gets room 205 at check-in. Inventory is one row per room type per night, holding
  `total`, `booked` and that night's rate (weekday or weekend).
* **Rules** (all in `hotel.yaml`): check-in 3 PM, check-out 11 AM, 12% occupancy tax, stays up to
  14 nights, bookable 30 nights ahead. A **deposit** of the first night plus tax is required for
  the Juniper Suite and for any stay of 3+ nights. **Free cancellation** until 48 hours before
  check-in time; after that, one night (rate plus tax) is charged, from the deposit first.
* **Money is integer cents** everywhere; dates are the hotel's local dates (America/Los_Angeles).

### Reservation lifecycle

```
                 deposit recorded                    cancel
   (book) ──► held ───────────────► confirmed ───────────────► cancelled
     │          │  10 minutes, unpaid                              ▲
     │          └──────────────────► expired                       │
     └──── no deposit needed ──────► confirmed ────────────────────┘
```

A **held** reservation already owns its room: the race for the last room is settled before any
money moves, so nobody is charged for a room they can't have. If nobody pays within 10 minutes the
hold expires and the room is released (lazily, on the next read or write). If a deposit arrives
after expiry, the PMS takes the room back when it is still free, and otherwise records the payment
and answers `409 hold_expired` so the caller refunds it.

### Endpoints

Full schemas at `http://localhost:8001/docs`. Errors always have one shape:
`{"error": {"code": "sold_out", "message": "...", "details": {...}}}`. Branch on `code`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/room-types` | Room types, occupancy, and the range of nightly rates on sale |
| GET | `/availability?check_in=&check_out=&adults=&children=&room_type=` | For every room type: rooms free on *every* night, nightly rates, subtotal, tax, total, deposit required, whether the party fits |
| POST | `/reservations` | Book. Optional `Idempotency-Key` header makes retries safe. `201` with status `confirmed` or `held` |
| GET | `/reservations/{confirmation_number}` | Look up a reservation, including payments and `version` |
| GET | `/reservations?last_name=&phone=` | Upcoming reservations by last name (case-insensitive), optionally narrowed by phone |
| PATCH | `/reservations/{confirmation_number}?dry_run=` | Change dates, room type, guests or contact details. All or nothing. `dry_run=true` returns the new total without changing anything |
| POST | `/reservations/{confirmation_number}/cancel?dry_run=` | Cancel and release the nights. Returns the fee and the deposit refund due |
| POST | `/reservations/{confirmation_number}/payments` | Record a deposit or refund result from the gateway, declines included. Idempotent on `gateway_reference` |
| GET | `/admin/consistency` | Recount every night from the reservations and compare with the inventory counters |

Changes and cancellations accept `expected_version` (from the last read). If the reservation
changed since then, the PMS answers `409 version_conflict` instead of overwriting the newer change.

| Error code | HTTP | Meaning |
|---|---|---|
| `sold_out` | 409 | Some night has no room of that type; `details.unavailable_nights` lists them |
| `invalid_dates`, `stay_too_long`, `outside_booking_window` | 422 | Past dates, check-out before check-in, over 14 nights, beyond the 30-night horizon |
| `too_many_guests`, `unknown_room_type`, `invalid_request` | 422 | Party too big for the room, bad code, malformed request |
| `not_found` | 404 | No such confirmation number |
| `version_conflict` | 409 | Changed since you read it; read again |
| `not_modifiable`, `not_cancellable` | 409 | Wrong status, or the stay has started |
| `idempotency_conflict` | 409 | The same `Idempotency-Key` was used for a different booking |
| `hold_expired`, `reservation_cancelled` | 409 | A deposit arrived that can't be applied; `details.refund_due_cents` says what to refund |
| `refund_exceeds_deposit` | 422 | Refunds can't exceed the deposit paid |

```bash
# What's free for two adults, Friday to Sunday?
curl 'localhost:8001/availability?check_in=2026-12-18&check_out=2026-12-20&adults=2'

# Book a Garden King. Repeating this exact call returns the same reservation.
curl -X POST localhost:8001/reservations -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: call-0001-booking-1' \
  -d '{"room_type_code": "KING", "check_in": "2026-12-22", "check_out": "2026-12-24", "adults": 2,
       "guest": {"first_name": "Ana", "last_name": "Lima", "phone": "+1 707 555 0101"}}'

# Quote a cancellation without doing it
curl -X POST 'localhost:8001/reservations/517204/cancel?dry_run=true'
```

### How double-booking is prevented

Three layers, each enough on its own for a different failure:

1. **The claim is one conditional statement.** Booking runs
   `UPDATE inventory SET booked = booked + 1 WHERE room_type_code = ? AND night >= ? AND night < ? AND booked < total RETURNING night`
   and succeeds only if every night of the stay came back. The `WHERE` clause *is* the
   availability check, evaluated atomically with the increment, so there is no earlier "is it
   free?" read whose answer can go stale. If one night is full, the transaction rolls back and no
   night is taken; the nights that didn't come back are the ones reported as unavailable.
2. **Writes are serialized.** Every write runs in `BEGIN IMMEDIATE`, which takes SQLite's write
   lock up front. Concurrent writers, whether threads or separate server processes, queue (with a
   10-second busy timeout) instead of interleaving.
3. **The database refuses an overbooked state.** `CHECK (booked >= 0 AND booked <= total)` on the
   inventory table, so even a bug in application code can't commit an oversold night.

A change releases the old nights and claims the new ones **in the same transaction**, so moving
or extending a stay in the last room works, and a change that fails leaves the original intact.

Proof, in increasing realism:
* `tests/test_concurrency.py`: 20 threads racing for the last Suite; overlapping stays that all
  share one night; 6 separate OS processes; and random concurrent bookings, changes and
  cancellations. After **every** test, the fixture recounts each night from the reservations and
  compares it with the counter.
* `make race`: 20 HTTP callers released at the same instant against a 4-process server. Output:
  one `201`, nineteen `409 sold_out`, requests served by all 4 processes, recount clean.

**Moving to Postgres:** the same statement works under `READ COMMITTED`, because the row lock
makes the second writer re-check `booked < total` after the first commits. `BEGIN IMMEDIATE` has
no equivalent there. Instead, lock the nights in date order (`SELECT ... ORDER BY night FOR UPDATE`)
so two overlapping stays can't deadlock.

## The payment gateway (mock)

A small, Stripe-shaped sandbox in [`payments/`](payments/), run as its own service with its own
database. It shares no code with the PMS, just as a hotel's PMS and its payment provider wouldn't.
No real money moves, and **only test cards work** (any future expiry, any 3-digit code):

| Card | Result |
|---|---|
| `4242 4242 4242 4242`, `5555 5555 5555 4444` | Approved, with a receipt id |
| `4000 0000 0000 0002` | Declined: `card_declined` |
| `4000 0000 0000 9995` | Declined: `insufficient_funds` |
| `4000 0000 0000 0069` | Declined: `expired_card` |
| `4000 0000 0000 0127` | Declined: `incorrect_cvc` |
| `4000 0000 0000 7775` | **Slow processor**: answers after `PAYMENTS_SLOW_SECONDS` (default 6), so a caller with a shorter timeout gives up, but the charge still succeeds |

To simulate a failure on demand whatever the card, use `POST /v1/test/next-charge {"outcome": "insufficient_funds"}`.
The forced outcome applies to the next charge only.

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/tokens` | Swap card details for a token. Only brand and last four digits are kept |
| POST | `/v1/charges` | Charge a token. **Requires `Idempotency-Key`.** `201` with `status` `succeeded`, `declined` (+ `decline_code`) or `processing` |
| GET | `/v1/charges?idempotency_key=` | What happened to the charge sent with this key. `404` means no charge was made |
| GET | `/v1/charges/{id}` | A charge by id |
| POST | `/v1/refunds` | Refund all or part of a succeeded charge. **Requires `Idempotency-Key`** |
| POST | `/v1/test/next-charge` | Force the next charge's outcome |

Two rules every client must follow, and the agent does:

1. **One idempotency key per payment attempt.** Sending the same request again with the same key
   returns the original result and never charges twice. The agent uses keys like
   `<call id>:<confirmation number>:deposit:<attempt>`. A new card is a new attempt, so it gets a
   new key. Retrying after a timeout is the *same* attempt and reuses the key.
2. **A timeout means "unknown", not "failed".** After a timeout, look the charge up by its key:
   `processing` means wait, `succeeded` means it went through, `404` means it never arrived and a
   retry with the same key is safe. Retrying blindly with a new key is how people get charged twice.

**Card data.** The gateway stores no card numbers: a token keeps brand, last four, expiry and which
scripted outcome its test card triggers. Card fields are `SecretStr` (masked in logs and reprs),
and validation errors never echo submitted values. The voice agent never sees card numbers either:
the caller enters them on a separate secure channel that talks to `/v1/tokens` directly, and the
agent only gets back the token, brand and last four. In the text demo that channel is a masked
keypad prompt; in production it would be DTMF capture such as Twilio `<Pay>`, or a payment link
sent by SMS.

```bash
# Tokenize a declining card, then charge it (the key makes the call safe to repeat)
curl -X POST localhost:8002/v1/tokens -H 'Content-Type: application/json' \
  -d '{"number": "4000 0000 0000 0002", "exp_month": 12, "exp_year": 2030, "cvc": "123"}'
curl -X POST localhost:8002/v1/charges -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: call-0001:731500:deposit:1' \
  -d '{"amount_cents": 50288, "card_token": "tok_...", "reference": "731500"}'
```

## The knowledge base

The hotel's knowledge is plain markdown in [`properties/juniper-house/kb/`](properties/juniper-house/kb/):
34 sections across policies, rooms and amenities, hours and contact, location and nearby, and FAQs.
Hotel staff could edit it without touching code. Every `##` section starts with a `Covers:` line
saying which questions it answers:

```markdown
## Pets
Covers: dogs, cats and other pets, pet fee, service animals, emotional support animals

- Dogs are welcome: up to two dogs per room, each under 50 pounds, for a $75 cleaning fee per stay (not per night).
```

**How the agent uses it.** The system prompt gets a table of contents generated from the `Covers:`
lines: section ids and topics, no facts. The agent fetches whole sections by id with a lookup
tool, and answers hotel questions only from what it fetched. If the sections don't answer the
question, it says it doesn't have that information and offers a message or a transfer instead of
guessing. Every factual answer can be traced to the sections fetched in that call.

**Why not embeddings.** With 34 curated sections, letting the model pick from a table of contents
is more predictable than fuzzy search and has nothing to tune. Lookup sits behind one function,
so a property with a large knowledge base (menus, events, local guides) can swap in keyword or
vector search without touching the prompt or the tool.

**Two sources of truth, tested to agree.** The PMS enforces the rules (check-in time, 48-hour
cancellation window, deposits, tax, stay limits, room occupancy); the knowledge base explains
them to callers. `tests/test_kb.py` checks that the wording in the knowledge base still matches
`pms/hotel.yaml`. A malformed section, such as one missing its `Covers:` line, fails when the
agent starts, not in the middle of a call.
