# Demo script (5 to 10 minutes)

A walkthrough of live calls that covers every scenario in the brief, using the browser console.
Lines in `code` are what to say (or type) as the caller; June's exact words will vary, so react to
them naturally.

## Before recording

```bash
make seed        # note the race weekend it prints: "Juniper Suite ... Fri Dec 18 -> Sun Dec 20 (one Suite left ...)"
make up          # leave running
```

* Open http://localhost:8000 in **two Chrome windows side by side** (window A and window B), and
  allow the microphone when Chrome asks. Headphones give the cleanest line; if you use speakers,
  echo cancellation keeps June from hearing herself. Either way, check your recorder captures the
  computer's sound, not just your microphone.
* Replace `<Friday>` below with the race weekend's Friday from the seed output.
* Hand-offs transfer only while a department is open: the front desk 7 AM to 11 PM Pacific (8:30 PM
  to 12:30 PM IST), the reservations office weekdays 9 AM to 5 PM Pacific. Outside those hours June
  takes a message instead, which is also a clean hand-off to show.
* The line is open for the whole call: just talk, and talk over June to cut in. Both windows hear
  your microphone, so **mute the window you're not talking to** (or type in it).
* The first note in each call says how it's connected: "Listening with Deepgram the whole call" and
  "June's voice streams from Cartesia". If it says Chrome's recognizer or Chrome's voice instead, a
  key is missing from `.env` (or the console needs a restart).

## 1. What this is (0:00 to 0:45)

The README's architecture diagram: caller, channel, engine, model, tools, knowledge base, PMS,
payment desk, gateway, hand-off. Say what's deep (the race, the money flows, the guards in code,
config per hotel) and what's stubbed (telephony, one rate plan).

## 2. The race at the database (0:45 to 1:30)

In a terminal:

```bash
make race
```

Point at: 20 callers released at once, one `201`, nineteen `409 sold_out`, served by several
server processes, and the recount from the reservations matching every night. Show the
`UPDATE ... WHERE booked < total RETURNING night` in `pms/service.py` (`_claim`).

## 3. Questions answered from the knowledge base (1:30 to 2:30)

Window A, **Call the hotel**, then:

* `Hi, what time is check-in, and is there parking?`
* `Can I bring my dog? She's a 30-pound beagle.`
* `Do you have a pool?`

Point at the stage directions under each line ("Looked up parking"), click one to show the facts
June fetched, and note that everything she said ($20 a night parking, $75 per stay for the dog, no
pool) is in them. Point at the reply time under her name and in the line panel ("June answered in
1.4 s"): from the end of your turn to her first sound.

**Cut her off** (the moment to slow down for): ask `What's near the hotel? Any good restaurants?`,
and while she's answering, say `Sorry, actually, is breakfast included?` She stops mid-sentence. In
the record, the part you never heard is struck through and marked "cut off", and she answers the
breakfast question without starting over: the engine told the model exactly which words you heard.
Then say `mm-hmm` while she talks: she keeps going. **Hang up.**

## 4. Deposit, a declined card, and the race for the last room (2:30 to 5:00)

Windows A and B, **Call the hotel** in both:

1. A: `Hi, is the Juniper Suite free from <Friday> for two nights? Two adults.`
2. B: the same line. Both callers are quoted the last suite.
3. A: `Yes please, book it. Ana Lima, and the number I'm calling from is fine.` Spell it when asked:
   `L, I, M, A.` Confirm the read-back. The booking is **held** and June states the deposit.
4. A: `Yes, I'll pay it now.` The secure keypad opens. Click **declined**, then **Pay**. Point at:
   the card went to the gateway, June stays neutral, the room stays held.
5. A: `Let me try another card.` Keypad: **approved**, **Pay**. Confirmed, with the confirmation
   number read in groups of three.
6. B: `Yes, please book it. Priya Nair.` June hears `sold_out` and says plainly that someone just
   booked it, then offers the alternatives that came back in the same tool result.
7. B: `OK, the king room then.` Booked.

## 5. Change and cancel an existing booking (5:00 to 6:30)

Window A, new call:

* `Hi, this is Maria Alvarez, confirmation 4 8 2 9 1 3. Can I stay one more night?`
  Point at "Verified the caller", then "Quoted the change" before anything changes.
* `Yes, that's fine.` The change commits exactly what was quoted. **Hang up.**

Window B, new call:

* `Hi, James Carter here, booking 5 1 7 2 0 4. I need to cancel. Is there a fee?`
* `OK, please cancel it.`

Optional: `This is Priya Shah, 6 3 9 0 5 8, I need to cancel.` She arrives tomorrow, inside the 48
hours, so the tool sends it to the front desk and June hands off.

## 6. Against policy (6:30 to 7:30)

Window A, new call:

* `Do you have a AAA rate? I saw it for 150 dollars online, can you match that?`
  There is no discount tool; June looks up the rates policy and offers the real rate.
* `Actually, I need six rooms tonight for my team. Can you give us a group discount?`
  Groups go to the reservations office: a transfer when it's open, a callback message when not.

## 7. A bad line and a clean hand-off (7:30 to 8:30)

Window B, new call. Tick **Bad line**, then:

* `Hi, I need a, uh, room for the... weekend, two of us`
* `The king one, yes, book it`
  Point at the phone-system notes, and at "Tried to book: line unclear": nothing is booked on a
  turn that was heard unclearly.
* `Sorry, what?` That's the third unclear turn in a row, so the system tells June to offer the
  front desk, and she does.
* `Yes please.` With Bad line still ticked this is the fourth unclear turn, so the engine hands you
  to the front desk itself: a fixed line, no model call, and a note for staff with your last words.
  (Untick Bad line before saying it to see June hand off with her own summary instead.)

## 8. Under the hood (8:30 to 10:00)

* Click a stage direction to show the raw tool input and result.
* One call's log: `tail -5 var/calls/<call id>.jsonl` (turns, tool calls, model latency, cached
  prompt tokens).
* The `make eval` summary from a run done beforehand: one line per scenario, with the checks.
* Close on two trade-offs: settling the race in the database rather than in the agent, and why
  money flows run in code rather than through the model.
