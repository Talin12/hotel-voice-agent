# The Juniper House: a hotel voice agent with its own PMS and payment gateway

A voice AI front-desk agent for a fictional 20-room boutique hotel, backed by a dummy property
management system (PMS) and a mock payment gateway, all built here.

> **Status:** checkpoint 1 of 5. The PMS is complete and tested. The payment gateway, knowledge
> base, agent and the full write-up follow.

## Quickstart (PMS)

Requires Python 3.11+. No API keys are needed for anything in this section.

```bash
make setup        # virtualenv + dependencies
make test         # 35 tests, including the booking races
make race         # 20 callers, 1 room, 4 server processes, over HTTP
make seed         # var/pms.db: 30 nights of rates and inventory plus demo reservations
make pms          # API on http://localhost:8001, interactive docs at /docs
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
