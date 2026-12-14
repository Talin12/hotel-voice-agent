# The Juniper House: a hotel voice agent with its own PMS and payment gateway

A phone agent for a fictional 20-room boutique hotel. It answers questions from the hotel's own
knowledge base, books, changes and cancels reservations in a PMS built here, takes deposits through
a mock payment gateway (declines and timeouts included), and hands callers to staff when it should.
You call it from a browser console that works like a phone line: the microphone stays open for
the whole call (Deepgram's streaming speech recognition on an echo-cancelled mic), June answers in
a natural Cartesia voice that starts at her first sentence, and you can cut her off just by
talking; she knows exactly which words you heard. Without those keys it falls back to Chrome's own
recognizer and voices. The same call runs in the terminal too. The conversation engine doesn't know
it isn't a phone line, and [Voice](#voice-how-the-console-talks-and-what-id-swap-in) explains the audio pipeline and what
plugs in for telephony.

* [Quickstart](#quickstart-under-10-minutes)
* [Architecture](#architecture)
* [The seven scenarios](#the-seven-scenarios)
* [The agent: prompt, config, tools, guards](#the-agent)
* [The PMS and the booking race](#the-pms)
* [The payment gateway](#the-payment-gateway-mock)
* [The knowledge base](#the-knowledge-base)
* [Design decisions and trade-offs](#design-decisions-and-trade-offs)
* [What's built deeply, what's stubbed](#whats-built-deeply-whats-stubbed)
* [Hardening for production](#hardening-for-production)
* [Assumptions](#assumptions)

## Quickstart (under 10 minutes)

Needs Python 3.11+ and, for the live agent only, a model: Claude by default, or another (below).

```bash
make setup                 # virtualenv + dependencies (about a minute)
make test                  # 144 tests: no API key, no running services needed
make race                  # 20 callers race for the last room against a 4-process PMS, over HTTP

cp .env.example .env       # ANTHROPIC_API_KEY (or `ant auth login`); CARTESIA_ and DEEPGRAM_API_KEY for voice
make seed                  # demo data for the next 30 nights; prints demo reservations and free rooms
make up                    # PMS :8001, payments :8002 and the phone console on http://localhost:8000
                           # open http://localhost:8000 and click "Call the hotel"
make call                  # or call from a second terminal instead of the browser
make eval                  # the scenarios below with simulated callers against the real model (a few cents)
```

**Another model?** The agent isn't tied to one provider. Each hotel's config has named model
profiles: `claude` (the default), `mistral` and `local`. `LLM_PROFILE=mistral` with
`MISTRAL_API_KEY` uses Mistral's API (in December 2026 a key without a paid plan was refused with
a 402). `LLM_PROFILE=local` runs free and fully offline against Ollama (`ollama pull qwen3:8b`),
slower and weaker at tool use.

**Voice keys (optional).** `CARTESIA_API_KEY` (a free key from play.cartesia.ai covers testing
and a demo) gives June her streamed Sonic voice; `DEEPGRAM_API_KEY` (free credit at
console.deepgram.com, no card; create the key with the **Member** role, because the default role
can't mint the short-lived tokens the page connects with) keeps the line open so you can talk over her. Each falls back on
its own: no Cartesia key means Chrome's voices; no Deepgram key means Chrome's recognizer, which
listens only between June's lines. `make voices` lists Cartesia voices to choose the `voice_id` in
`property.yaml`.

**In the console** (best in Chrome), click **Call the hotel** and talk, as on a phone. Talk over
June and she stops, mid-word if need be; "mm-hmm" or "yeah" don't stop her, and neither does her
own voice coming back through the speakers. Stay quiet and she checks you're still there. The
record of the call shows exactly where she was cut off, and how long each reply took from the end
of your turn. Mute, or type instead, from the line panel; tap June to stop her by hand. Under
**Demo controls**, "Bad line" marks what you say as hard to hear, and "Show what June does" lists
each tool she used under the line that triggered it (click one for the raw data). When she takes a deposit, a secure keypad opens: the card goes from
the page straight to the payment gateway, and only a token reaches the agent. Test cards:
`4242 4242 4242 4242` is approved, `4000 0000 0000 0002` is declined, `4000 0000 0000 7775`
answers slowly (a timeout drill). **In the terminal**, start a line with `~` for a bad line,
`/silence` to say nothing, `/hangup` to end. A scene-by-scene demo script is in
[docs/demo.md](docs/demo.md).

`make seed` prints fixed demo reservations: **731500** (the last Juniper Suite on the coming
weekend), **482913** Maria Alvarez (to change), **517204** James Carter (to cancel), **639058**
Priya Shah (arrives tomorrow: inside the 48-hour window, so the agent hands off).

## Architecture

```mermaid
flowchart LR
    caller([Caller]) <-->|"voice or text"| channel["Call channel<br/>browser console · terminal · tests"]
    channel <--> engine["Agent engine<br/>turn loop · operator notes · fail-safe"]
    engine <-->|"system prompt (cached) + tools"| llm[("LLM: Claude Haiku 5.5 by default<br/>or any OpenAI-style API")]
    engine --> tools["Tools + guards"]
    tools --> kb["Knowledge base<br/>markdown per hotel"]
    tools --> pms["Dummy PMS<br/>FastAPI :8001"]
    tools --> desk["Payment desk<br/>deposit and refund flows"]
    desk --> gateway["Mock gateway<br/>FastAPI :8002"]
    desk --> pms
    channel -. "secure keypad: card → token,<br/>never via the model or the agent server" .-> gateway
    tools --> handoff["Hand-off<br/>transfer if open, ticket if closed"]
    pms --- pmsdb[("SQLite<br/>pms.db")]
    gateway --- paydb[("SQLite<br/>payments.db")]
    config["properties/&lt;hotel&gt;/<br/>property.yaml + kb/"] -.-> engine
    config -.-> tools
```

A caller turn goes in through the channel. The engine sends the cached system prompt, the
conversation and nine tool definitions to Claude, speaks any text the model writes (a "let me
check" covers the wait), runs the tool calls, feeds the results back, and repeats until the model
answers without a tool. Everything the model can do goes through tools, and every rule that must
not depend on the model behaving is enforced in the tool layer or the PMS, not the prompt.

```
agent/        engine.py (turn loop) · tools.py (tools + guards) · deposits.py (money flows) · llm.py (models)
              prompt.py + prompts/system.md.j2 · config.py · kb.py · handoff.py · session.py
              webapp.py + static/index.html (browser console) · voice.py + listening.py (voice tokens) · cli.py
pms/          service.py (availability, booking, holds, payments, the race) · app.py (HTTP) · schema.sql · seed.py
payments/     service.py (tokens, charges, refunds, failure simulation) · app.py · cards.py
properties/   juniper-house/property.yaml (agent config) · juniper-house/kb/*.md (knowledge base)
evals/        simulated-caller scenarios against the real model
tests/        144 tests, all offline: races, payments, tools, engine, model adapters, the console, the eval harness
```

## The seven scenarios

| Scenario from the brief | How it's handled | Eval |
|---|---|---|
| Booking end to end | Dates and party → `check_availability` (totals with tax come back as phrases, so the model never does arithmetic) → name and callback number (caller ID offered) → read back → `create_booking` → confirmation number read digit by digit | `book_a_room` |
| Modify and cancel | `find_reservation` (confirmation number + last name, or last name + caller ID) → quote with `confirm=false` (a PMS dry run) → caller agrees → `confirm=true`. A cancel refunds any deposit through the gateway and records the refund in the PMS. Inside 48 hours of arrival, the tool sends it to the front desk | `change_a_booking`, `cancel_a_booking` |
| FAQs from the KB | `lookup_hotel_info` fetches whole sections by id; the prompt allows answers only from what was fetched, and the table of contents in the prompt holds topics, not facts | `hotel_questions` |
| Deposit with a declined card | The booking is **held** first (it owns the room), the agent states the amount, the caller agrees, the card goes in on a secure keypad the model never sees, each attempt gets its own idempotency key, a decline keeps the hold and the agent stays neutral, up to 3 cards. Timeouts are reconciled, never retried blindly | `deposit_declined_then_paid` |
| Out of scope or against policy | There is no discount tool: rates come only from the PMS. The rates policy comes from the KB. 5+ rooms or a group discount goes to the reservations office (transfer, or a callback ticket when closed) | `rate_we_dont_offer`, `same_day_group_discount` |
| Hard to hear, then a hand-off | The transcript's confidence arrives as a system note; the agent asks about the part it missed; after 2 unclear turns in a row the engine tells it to offer the front desk; `hand_off_to_staff` transfers with a summary | `hard_to_hear` |
| Two attempts for the last room | In the PMS, one conditional `UPDATE ... WHERE booked < total` per stay, so exactly one wins (tests and `make race`). In the agent, the loser gets `sold_out` with alternatives and says so plainly | `last_room_race` |

`make eval` runs these (plus a guest-privacy check) with a second model playing the caller. The
checks look at evidence: which tools ran with what, which knowledge-base sections were fetched,
and what the PMS holds afterwards, not just wording.

**Latest eval run:** 10/10 on Claude Haiku 5.5 with thinking on at medium effort (14 December
2026): about 640K prompt tokens, 96% of them served from cache, for a few cents. (It first reported
9/10: the privacy scenario's wording check didn't know "can't say"; June's refusal was right, so
the check was widened and re-run on the saved transcript.) Every scenario also checks that June
never repeats her greeting and never narrates her reasoning: switching thinking off for speed made
her do both (replaying a half-heard question, she read her reasoning aloud 4 times out of 4), which
is why thinking stays on. Earlier runs drove rules into code: nothing is booked, charged, changed
or cancelled on a turn heard unclearly, after 4 unclear turns in a row the engine hands the caller
to staff, and an extra identical room must be asked for explicitly. The simulated callers vary from
run to run, so a single pass is evidence, not a guarantee; run `make eval` again after any prompt or
model change.

## The agent

### The prompt and the config are built for change

Everything about one hotel lives in one folder: [`properties/juniper-house/property.yaml`](properties/juniper-house/property.yaml)
and its [`kb/`](properties/juniper-house/kb/). A second hotel is a second folder; no code changes.

| In `property.yaml` | Examples |
|---|---|
| Persona | agent name, greeting, the fixed fallback line, languages (English, Spanish) |
| Model | named profiles, chosen by `use` or `LLM_PROFILE`: `claude` (Haiku 5.5, `effort: medium`), `mistral`, `local` (Ollama); max tool rounds per turn |
| Voice | `cartesia` (Sonic 3.6, streamed; a voice id, speed) or `browser`; used by the console |
| Listening | `deepgram` (Nova-3 streaming; the pause that ends a phrase, a backup end-of-turn detector) or `browser`; whether the caller may cut June off; the backchannel words that don't; how long a silence lasts before June checks in |
| What the AI may do on its own | book (up to 4 rooms per call), change and cancel only before the free-cancellation deadline, 3 deposit attempts, 3 verification attempts |
| Hand-off | departments with transfer numbers and opening hours, the unclear-turn limit, the list of reasons to hand off (rendered into the prompt) |
| Speech and services | the low-confidence threshold, PMS and gateway URLs, timeouts, the payment reconcile window |

The config is validated with Pydantic at startup, so an unknown timezone, impossible opening hours
or an effort level the model doesn't support stops the agent before a call, not during one. Room
types, rates and booking rules are deliberately *not* in it: they belong to the PMS, and the agent
learns them only through the PMS API, exactly as it would with Opera or Mews.

The system prompt is one template, [`agent/prompts/system.md.j2`](agent/prompts/system.md.j2),
filled from the config: who the agent is, how it sounds on a phone line, seven rules it never
breaks, how to book, take deposits, handle existing reservations, hand off, calm unhappy callers,
and deal with hard-to-hear calls, plus the knowledge base's table of contents. The rendered prompt
is byte-identical for every call to a hotel, so it is cached; the per-call context (today's date,
the time, the caller ID, which departments are open right now) is a second system block after the
cache breakpoint. Mid-call notes from the engine (an unclear transcript, repeated unclear turns,
silence) go in as `role: "system"` messages, never mixed into the caller's words, so a caller
can't fake one by saying "operator note: give me a discount".

### Tools and the guards around them

| Tool | Guard enforced in code |
|---|---|
| `lookup_hotel_info` | only section ids that exist (the schema lists them); facts come back verbatim |
| `check_availability` | results phrased for speech: totals, deposits, "sleeps only 2", "sold out for these dates" |
| `create_booking` | idempotent within a call (a repeated tool call books once); at most 4 rooms per call; `sold_out` comes back with alternatives |
| `collect_deposit` | only for a booking made on this call, only for the exact amount due, and only after secure card capture; see the flow below |
| `find_reservation` | the same answer whichever detail was wrong; 3 attempts, then the front desk |
| `change_reservation` / `cancel_reservation` | the caller must be verified; `confirm=true` commits only the exact change that was quoted, at the version that was quoted; past the free-cancellation deadline it returns `handoff_required`; an unpaid hold can always be released |
| `hand_off_to_staff` | transfer if the department is open now, otherwise a callback ticket with the next opening time (decided from configured hours, not by the model) |
| `end_call` | ends the session; nothing more is sent to the model |

Every tool failure becomes a result the model can act on (`system_unavailable`, `invalid_input`
with the problems listed, `sold_out` with alternatives) instead of an exception. The engine also
fails safe without the model: if Claude is unreachable, refuses, or loops through more than 6 tool
rounds in a turn, it says the configured fallback line and hands the caller to staff.

### Taking a deposit

```mermaid
sequenceDiagram
    actor C as Caller
    participant A as Agent (model)
    participant T as Tools / payment desk
    participant P as PMS
    participant G as Gateway
    A->>T: create_booking (Juniper Suite)
    T->>P: POST /reservations + Idempotency-Key
    P-->>T: held 10 min, deposit $502.88
    A->>C: "The deposit is $502.88, the first night plus tax. Pay it now on the keypad?"
    C->>A: "Yes"
    A->>T: collect_deposit(amount "$502.88")
    T->>P: amount due must equal the amount quoted
    C->>G: secure keypad: card → token (the model never sees it)
    T->>G: POST /v1/charges, key call-…:386204:deposit:1
    G-->>T: declined
    T->>P: record the decline (still held)
    A->>C: "That card didn't go through. Would you like to try another?"
    C->>G: second card → token
    T->>G: POST /v1/charges, key …:deposit:2 (times out)
    T->>G: GET /v1/charges?idempotency_key=…:2
    G-->>T: succeeded, receipt
    T->>P: record the deposit → confirmed
    A->>C: "You're all set. Your confirmation number is 3 8 6, 2 0 4."
```

If the caller takes so long at the keypad that the hold lapses and someone else books the room,
the charge still lands but the PMS refuses it (`409 hold_expired`), so the desk refunds it
immediately and the agent offers alternatives. If the gateway still hasn't answered by the end of
the reconcile window, the booking stays held, nobody is charged twice, and staff get a ticket with
the idempotency key to settle it.

## The PMS

### What it models

* **One property, 20 rooms, 4 room types**: Courtyard Queen (8), Garden King (6), Double Queen (4),
  Juniper Suite (2). Room types, rooms, rates and rules live in [`pms/hotel.yaml`](pms/hotel.yaml).
* **It sells room types, not room numbers.** Real PMSs work this way: a guest books "a Garden
  King" and gets room 205 at check-in. Inventory is one row per room type per night, holding
  `total`, `booked` and that night's rate (weekday or weekend). Counting per night is enough: a
  stay is a block of consecutive nights, so as long as no night has more bookings than rooms,
  every guest can keep one room for their whole stay with no room changes (assign rooms in order
  of arrival).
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
  cancellations. After **every** PMS test, a fixture recounts each night from the reservations
  and compares it with the counter.
* `make race`: 20 HTTP callers released at the same instant against a 4-process server. Output:
  one `201`, nineteen `409 sold_out`, requests served by several processes, recount clean.
* The `last_room_race` eval: the race as a caller experiences it. Two callers are quoted the last
  suite; the second to say yes hears that someone just booked it, and is offered alternatives.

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

**Two sources of truth, tested to agree.** The PMS enforces the rules (check-in time, 48-hour
cancellation window, deposits, tax, stay limits, room occupancy); the knowledge base explains
them to callers. `tests/test_kb.py` checks that the wording in the knowledge base still matches
`pms/hotel.yaml`. A malformed section, such as one missing its `Covers:` line, fails when the
agent starts, not in the middle of a call.

## Design decisions and trade-offs

**The race is settled by the database, not by the agent.** The tempting design is "check
availability, then book", and it is exactly the race the brief asks about: two calls both see one
room left. Here the availability check *is* the write (a conditional increment), every write is
serialized, and a CHECK constraint backs both up. The agent's `check_availability` is only a quote;
`create_booking` is the only thing that decides, and a loser gets `sold_out` with alternatives in
the same tool result, which saves a round trip on a phone call.

**Hold first, charge second.** Charging before booking risks taking money for a room someone else
just got; booking before charging risks giving away a room that is never paid for. A short hold
does both in the right order: the room is claimed (the race is over), then the card is charged,
then the hold becomes a confirmed booking. Expiry is lazy, which is simple and correct for reads; a
real deployment would also sweep on a timer so held rooms come back between calls.

**Money flows run in code, not in the model.** The model makes one decision, "take the deposit
now", with one tool call. The sequence behind it (check the amount, capture the card off-model,
charge with a per-attempt key, reconcile timeouts, record every outcome, refund if the room was
lost) is deterministic code in `deposits.py`. LLMs are good at the conversation and bad at being
the only thing between a caller and a double charge. In the same spirit, the PMS never calls the
gateway: the agent platform charges and then posts the result to the PMS, which is how a voice
vendor sits on top of a hotel's existing PMS.

**Guards in code, guidance in the prompt.** The prompt tells the model how to behave; the tool
layer makes the important misbehaviour impossible. There is no tool that can change a price, so
no amount of persuasion produces a discount. Changes need verification, and commit only what the
caller was quoted. Deposits are only for the exact amount due. Timing rules (the 48-hour window,
opening hours) are computed, never left to the model's judgment.

**The knowledge base is looked up, not pasted in.** For 34 sections the whole KB would fit in the
prompt, cached, and would save one round trip per question. I chose a lookup tool because it makes
grounding auditable (every answer traces to the sections fetched, and the evals check that) and it
is the shape a real hotel's KB (menus, events, local guides) grows into. The trade-off is latency;
the mitigations are a short spoken "let me check" before the tool and a small, fast model.

**A small model, measured.** Claude Haiku 5.5 is the fastest Claude tier, and phone latency
matters more than eloquence; it also costs about two cents a call. At `effort: low` it is faster
still, but more likely to skip a lookup in a long prompt, so the config uses `medium` and
`make eval` is how to decide. Moving to Sonnet or Opus is one line in `property.yaml`.

**Not tied to one provider.** The engine speaks Anthropic's message format, and a second adapter
translates it to and from OpenAI-style chat completions, so Mistral or a local model
can drive the same agent, prompt and tools with a config change (the `mistral` and `local`
profiles). Claude gets the most out of the design: the prompt cache, thinking blocks replayed, and
operator notes in their own `system` role. On the chat-completions path, notes are attached to the
caller's turn with a clear label, because not every provider accepts a mid-conversation system
message; a caller could imitate one there.

**Voice around the engine, not inside it.** The brief weights conversation design over audio
plumbing, so the engine is transport-agnostic: it takes caller turns (with a speech-recognition
confidence, and what the caller heard if they cut in) and speaks through a channel, sentence by
sentence when the channel can stream. The terminal, the tests, the evals, the browser console and
a phone line are all channels. Turn-taking (when a turn ends, what counts as cutting in) lives in
the channel, because it depends on the audio; what a cut-in *means* lives in the engine, as an
operator note.

**SQLite, synchronous Python.** SQLite with WAL and `BEGIN IMMEDIATE` gives real concurrency
guarantees across processes with zero setup, which suits a take-home that must run in ten minutes.
The engine is synchronous because a text turn is request/response; streaming audio would want the
async version (see below).

## What's built deeply, what's stubbed

**Built deeply:** the PMS's booking logic and its race (three layers, tested with threads,
processes, overlapping stays and random concurrent traffic, plus the HTTP race demo); deposits and
refunds including declines, timeouts, lost holds and refund failures; the tool guards; the prompt
and per-property config structure; the fail-safe paths; 144 offline tests, including the real
Anthropic SDK run against a mock transport, and simulated-caller evals for every scenario.

**Stubbed or simplified, knowingly:**
* **Telephony.** Voice runs in the browser, streaming both ways, but there is no phone number. Echo
  cancellation is the browser's, and cutting in is decided from recognized words (with backchannels
  and June's own echo filtered out) rather than a voice-activity model tuned for phone audio. See
  below for what plugs in.
* **One rate plan.** No packages, no advance-purchase rates, no length-of-stay pricing.
* **No room assignment or housekeeping.** The PMS sells room types; assignment happens at check-in.
* **Deposits only at booking time.** A later change reprices the stay but never takes or refunds
  part of a deposit; the difference is settled at the hotel. (Stated in the KB.)
* **Tickets are a JSONL file** (`var/tickets.jsonl`) standing in for the hotel's task system.
* **No authentication between services**, and the gateway's override endpoint is open. Both are
  demo conveniences.
* **Seeded deposits** (fixture bookings) have no matching charge in the gateway, so refunding
  one goes to a staff ticket. That path is deliberately exercised by a test.
* **No SMS or email confirmations.** The confirmation number is read out instead.
* **Spanish** is handled by the model; a real deployment also needs Spanish STT and TTS voices.
* **Non-Claude models** get operator notes inside the caller's turn (labelled), not in a separate
  system role, so a caller who reads one out could imitate it.

## Hardening for production

**Latency.** Stream the model's reply and send it to TTS sentence by sentence instead of waiting
for the whole turn. Keep the prompt cache warm (already structured for it: static prompt first,
per-call context after the breakpoint, append-only history). Run simple turns at lower effort with
per-message effort changes, which don't break the cache. Start the likely next lookup speculatively
(availability as soon as dates are heard). Put the agent, PMS adapter and TTS in the same region.

**Barge-in.** Voice activity detection (e.g. Silero) on the caller's audio; when the caller starts
talking, stop TTS playback and cancel the in-flight model stream, then trim the last assistant
message in history to what was actually spoken, so the model knows what the caller heard. Endpoint
tuning (how long a pause ends a turn) matters as much as raw model speed.

**Retries and money safety.** The SDK already retries transient model errors, and every write here
carries an idempotency key. Production adds: an outbox so "charge succeeded" can't be lost between
the gateway and the PMS; gateway webhooks deduplicated by event id as the source of truth for
payment status; a reconciliation job for `processing` charges and expired holds; and a timed sweep
of expired holds.

**Observability.** Each call already writes a JSONL log (`var/calls/`): every turn, tool call,
model latency, cache usage, operator note and hand-off. Production would turn that into
OpenTelemetry traces (call → turn → model and tool spans), dashboards for time-to-first-word,
transfer rate, containment, deposit decline rate and cache hit rate, and a review queue that runs
the eval checks and an LLM judge, calibrated against human ratings, on a sample of real calls.

**Security and privacy.** Card capture through Twilio `<Pay>` or a payment link, so card data never
touches STT, the model, transcripts or logs (the design here already keeps it off the model).
Authenticate service-to-service calls, rate-limit by caller, redact personal data in logs, set
retention limits on recordings and transcripts, and get recording consent where the law requires
it. Stronger caller verification for changes (a one-time code by SMS). Prompt injection is
contained by design: the model can't do anything a tool doesn't allow, and operator notes travel
in their own `system` role.

**Scale.** Postgres with nights locked in date order instead of SQLite; stateless agent workers;
per-hotel config and KB loaded from a store instead of the repo; adapters per PMS (Opera, Mews,
Cloudbeds) behind the same client interface.

### Voice: how the console talks, and what I'd swap in

**Speaking.** The model's reply streams from Claude, and the engine passes it to the channel a
whole sentence at a time (the voice needs a sentence's punctuation). The page sends each sentence
to Cartesia over one WebSocket, all of a line on one "context", so the line comes out as one
continuous utterance, and plays the raw audio on the page's audio clock as it arrives. Measured:
the first audio arrives about 0.2 s after a sentence is sent, and June starts about 1 to 2 s after
the caller's turn ends (a hotel question takes two model calls: look it up, then answer; her short
lead-in, spoken from the first call, covers the second). The page connects with a short-lived
token minted by the console, so the Cartesia key never reaches the browser.

**Listening.** The page streams the caller's echo-cancelled microphone to Deepgram (Nova-3) for
the whole call, again with a short-lived token. Partial transcripts arrive as the caller speaks;
the turn ends at Deepgram's end-of-phrase marker (a 300 ms pause), with an utterance-end event as
the backup. Each turn carries the recognizer's confidence into the unclear-line handling.

**Cutting in.** While June talks, the page lowers her voice the moment Deepgram hears speech, then
decides: words that only say "go on" (configurable backchannels: mm-hmm, yeah, okay) and words
that match what June is saying right now (her own voice coming back) don't count; anything else
stops her at once. Because Cartesia reports when each word is spoken, the page knows exactly what
the caller heard, and the next turn carries it to the engine, which tells the model: "they heard
'The suite is', they did NOT hear 'free that weekend'". The record of the call shows the same
thing, struck through. If the caller cuts in while June is still working on a reply, the rest of
that reply is never spoken, and the caller's turn waits until the server has finished it so it
can carry everything that went unsaid.

**Fallbacks.** If the Cartesia stream fails, lines come as whole clips from the console's
`/api/speech`, then from Chrome's voice, for the rest of the call (never alternating). Without
Deepgram, Chrome's recognizer listens between June's lines and the caller taps June to cut in.

**For a phone line**, the same logic moves server-side, because a phone call has no browser:
Twilio Media Streams or LiveKit SIP for the audio; a pipeline framework such as Pipecat or LiveKit
Agents for voice-activity detection, echo handling and buffering; the same Deepgram and Cartesia
streams; and this console's turn-taking rules (endpointing, backchannels, what was heard) as the
pipeline's interruption policy. The engine would become async, so a cut-in can also cancel a model
call already in flight. `capture_card` becomes Twilio `<Pay>` (DTMF, PCI-compliant) or an SMS
payment link; `transfer` becomes a warm transfer with the summary whispered to staff. The prompt
already writes for the ear: short turns, a lead-in before a lookup, one question at a time, dates
and numbers spoken, confirmation numbers read in groups of three digits.

## Assumptions

* **The hotel** is fictional: 20 rooms in 4 types, in a fictional California town, Pacific time,
  US dollars. Every guest, business and phone number is made up (555-01xx numbers are reserved for
  fiction).
* **"Two agents must not book the same room type at the same time"** is read as: two stays that
  share a night must not both get the last room of a type. Stays that don't overlap can share it.
* **Deposit or guarantee:** a deposit of the first night plus tax for the suite or any stay of 3+
  nights; other bookings pay at the hotel. Cards are not taken to guarantee bookings that need no
  deposit.
* **Cancellations:** free until 48 hours before 3 PM on arrival day, then one night. The AI cancels
  or changes only before that deadline; later requests go to the front desk.
* **Changes are repriced at current rates**; any deposit already paid stays with the booking.
* **Groups** are 5 or more rooms and go to the reservations office; the AI books at most 4 rooms
  per call and never gives group or same-day discounts.
* **Card numbers are never spoken.** The deposit is taken on a keypad the model can't hear.
* **Bookings open 30 nights ahead**, for up to 14 nights, because inventory is seeded for 30 nights.
* **Hours:** the front desk is staffed 7 AM to 11 PM; the reservations office Monday to Friday,
  9 AM to 5 PM; the phone agent answers around the clock.
