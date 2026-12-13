# Demo script (5 to 10 minutes)

A walkthrough of a live call that covers every scenario in the brief. Lines in `code` are what to
type as the caller; the agent's exact words will vary, so react to them naturally.

## Before recording

```bash
make seed        # note the race weekend it prints: "Juniper Suite ... Fri Dec 18 -> Sun Dec 20 (one Suite left ...)"
make up          # terminal 1, leave running
```

Open three more terminals for calls (`make call`), and the README's architecture diagram in a
browser. Hand-offs transfer only while a department is open (front desk 7 AM to 11 PM Pacific,
reservations office weekdays 9 AM to 5 PM Pacific); outside those hours the agent takes a message
instead, which is also a valid hand-off to show. Replace `<Friday>` below with the race weekend's
Friday from the seed output.

## 1. What this is (0:00 to 0:45)

The architecture diagram: caller, channel, engine, Claude, tools, knowledge base, PMS, payment
desk, gateway, hand-off. Say what's deep (the race, the money flows, the guards, config per hotel)
and what's stubbed (audio, one rate plan).

## 2. The race at the database (0:45 to 1:30)

```bash
make race
```

Point at: 20 callers released at once, one `201`, nineteen `409 sold_out`, served by several
server processes, and the recount from the reservations matching every night. Show the
`UPDATE ... WHERE booked < total RETURNING night` in `pms/service.py` (`_claim`).

## 3. Questions answered from the knowledge base (1:30 to 2:30)

Terminal A, `make call`:

* `Hi, what time is check-in, and is there parking?`
* `Can I bring my dog? She's a 30-pound beagle.`
* `Do you have a pool?`
* `/hangup`

Point at the grey trace lines: `lookup_hotel_info` with the section ids it chose, and that every
fact said ($20 a night parking, $75 per stay for the dog, no pool) is in the fetched sections.

## 4. Deposit, a declined card, and the race for the last room (2:30 to 5:00)

Terminal A, `make call`, and terminal B, `make call`, side by side:

1. A: `Hi, is the Juniper Suite free from <Friday> for two nights? Two adults.`
2. B: the same line. Both callers are quoted the last suite.
3. A: `Great, book it please. Ana Lima, and the number I'm calling from is fine.`
   The booking is **held** and the agent states the deposit, the first night plus tax.
4. A: `Yes, I'll pay it now.` On the keypad prompt: `4000 0000 0000 0002`, then Enter twice.
   Point at: declined, the agent stays neutral, the room stays held, `attempts_left: 2`.
5. A: `Let me try another card.` Keypad: `4242 4242 4242 4242`. Confirmed, with the confirmation
   number read digit by digit.
6. B: `Yes, please book it for me. Priya Nair.` The agent hears `sold_out` and says plainly that
   someone just booked it, then offers the alternatives that came back in the same tool result.
7. B: `OK, the king room then.` Booked.

## 5. Change and cancel an existing booking (5:00 to 6:30)

Terminal A, `make call`:

* `Hi, this is Maria Alvarez, confirmation 4 8 2 9 1 3. Can I stay one more night?`
  Point at `find_reservation` (verification), then `change_reservation` with `confirm: false`
  (the quote) before any change happens.
* `Yes, that's fine.` Then `confirm: true` commits exactly what was quoted.
* `/hangup`

Terminal B, `make call`:

* `Hi, James Carter here, booking 517204. I need to cancel, is there a fee?`
* `OK, please cancel it.`

Optional: `This is Priya Shah, 639058, I need to cancel.` She arrives tomorrow, inside the 48 hours,
so the tool returns `handoff_required` and the agent hands off to the front desk.

## 6. Against policy (6:30 to 7:30)

Terminal A, `make call`:

* `Do you have a AAA rate? I saw it for 150 dollars online, can you match that?`
  No discount tool exists; the agent looks up the rates policy and offers the real rate.
* `Actually, I need six rooms tonight for my team. Can you give us a group discount?`
  Groups go to the reservations office: a transfer when it's open, a callback message when it's not.

## 7. A bad line and a clean hand-off (7:30 to 8:30)

Terminal B, `make call` (the `~` marks each line as a low-confidence transcript):

* `~hi I need a uh [inaudible] for the`
* `~the [inaudible] weekend um two`
* `~[inaudible] yes the`
  After two unclear turns the engine adds a note telling the agent to offer the front desk.
* `Yes please.` The call is transferred with a summary for staff.

## 8. Under the hood (8:30 to 10:00)

* The call log for one call: `tail -5 var/calls/<call id>.jsonl` (turns, tool calls, model
  latency and how many prompt tokens came from cache).
* `cat var/tickets.jsonl` if a message was taken.
* The `make eval` summary from a run done beforehand: one line per scenario, with the checks.
* Close on two trade-offs: settling the race in the database rather than the agent, and why
  money flows run in code rather than through the model.
