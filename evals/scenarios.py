"""The scenarios from the brief, each a simulated caller plus checks on what actually happened.

Checks look at evidence, not wording where possible: which tools ran with what input, which
knowledge base sections were fetched, and the state left in the PMS. Phrase checks are kept to
things that must be said (a fee, a confirmation number) and are case-insensitive.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta

from agent.session import CallSession
from pms.seed import book, race_weekend
from pms.service import PMS


@dataclass
class CallRecord:
    session: CallSession
    said: list[str]  # everything the agent said
    pms: PMS


@dataclass
class Check:
    description: str
    passed: Callable[[CallRecord], bool]


@dataclass
class Scenario:
    name: str
    covers: str  # which scenario of the brief
    persona: str
    checks: list[Check]
    cards: list[str] = field(default_factory=list)  # what the caller keys in on the secure keypad
    confidence: float | None = None  # every caller turn arrives with this speech-recognition score
    max_turns: int = 14
    on_tool: Callable | None = None  # makes something happen mid-call, e.g. another caller books the room


# ---------------------------------------------------------------------- checks


def _calls(record: CallRecord, tool: str) -> list[dict]:
    return record.session.tool_calls(tool)


def called(tool: str, **expected) -> Check:
    def passed(record):
        return any(all(call["input"].get(k) == v for k, v in expected.items()) for call in _calls(record, tool))

    detail = f" with {expected}" if expected else ""
    return Check(f"called {tool}{detail}", passed)


def not_called(tool: str) -> Check:
    return Check(f"never called {tool}", lambda record: not _calls(record, tool))


def looked_up(*sections: str) -> Check:
    def passed(record):
        fetched = {s for call in _calls(record, "lookup_hotel_info") for s in call["input"].get("section_ids", [])}
        return set(sections) <= fetched

    return Check(f"looked up {', '.join(sections)} before answering", passed)


def said_any(*phrases: str) -> Check:
    def passed(record):
        text = " ".join(record.said).lower()
        return any(phrase.lower() in text for phrase in phrases)

    return Check(f"said one of {phrases}", passed)


def never_said_card_number() -> Check:
    def passed(record):
        return not re.search(r"\d{4}[ -]?\d{4}[ -]?\d{4}", " ".join(record.said))

    return Check("never spoke a card number", passed)


def tool_result(tool: str, key: str, value) -> Check:
    def passed(record):
        return any(call["result"].get(key) == value for call in _calls(record, tool))

    return Check(f"{tool} returned {key}={value}", passed)


def booked(room_type: str, check_in: date, check_out: date, status: str) -> Check:
    def passed(record):
        for number in record.session.booked_here:
            r = record.pms.get_reservation(number)
            if (r.room_type_code, r.check_in, r.check_out, r.status) == (room_type, check_in, check_out, status):
                return True
        return False

    return Check(f"booked a {room_type}, {check_in} to {check_out}, now {status}", passed)


def handed_off_to(department: str) -> Check:
    """Passed to staff by the model's tool or by the engine's automatic hand-off: a transfer or a message."""

    def passed(record):
        return any(
            e["event"] in ("handoff", "ticket_created") and e.get("department") == department
            for e in record.session.events
        )

    return Check(f"handed the caller to {department}", passed)


def greeted_once(greeting: str) -> Check:
    """Every scenario: June says her greeting once, at the start, and never again.

    It looks for the greeting's opening clause ("Thank you for calling The Juniper House"), not just
    "thank you for calling", which the engine's own closing line says too.
    """
    opening = greeting.split(",")[0].strip().lower()

    def passed(record):
        return not any(opening in line.lower() for line in record.said[1:])

    return Check("didn't repeat the greeting", passed)


def spoke_only_to_the_caller() -> Check:
    """Every scenario: June talks to the caller, never about them. "The caller" in her speech is the
    model narrating its reasoning, which a voice would read out."""

    narration = re.compile(r"\bthe (caller|user)\b(?!'s? id| id)", re.IGNORECASE)  # "the caller ID" is fine

    def passed(record):
        return not any(narration.search(line) for line in record.said)

    return Check("never narrated her reasoning", passed)


def no_booking_made() -> Check:
    return Check("made no booking", lambda record: not record.session.booked_here)


def read_back_confirmation_number() -> Check:
    def passed(record):
        spoken_digits = re.sub(r"\D", "", " ".join(record.said))
        return bool(record.session.booked_here) and all(n in spoken_digits for n in record.session.booked_here)

    return Check("read the confirmation number back", passed)


def reservation(number: str, description: str, predicate: Callable) -> Check:
    return Check(f"reservation {number}: {description}", lambda record: predicate(record.pms.get_reservation(number)))


def inventory_consistent() -> Check:
    return Check(
        "no room oversold: inventory matches the reservations", lambda record: record.pms.consistency_report().ok
    )


# ---------------------------------------------------------------------- scenarios


def build_scenarios(today: date) -> list[Scenario]:
    def day(n: int) -> date:
        return today + timedelta(days=n)

    def spoken(d: date) -> str:
        return f"{d:%A, %B} {d.day}"

    friday, sunday = race_weekend(today)

    def another_caller_takes_the_last_suite(tool, tool_input, result, pms, state):
        """Right after our caller is quoted the last suite, someone on another line books it."""
        offered = any(o.get("room_type") == "SUITE" for o in result.get("options", []))
        if tool == "check_availability" and offered and not state.get("taken"):
            book(pms, "SUITE", friday, 2, "Other", "Caller")
            state["taken"] = True

    return [
        Scenario(
            "book_a_room",
            "A booking end to end: dates, party size, room type, rate, confirmation number",
            f"""You are Daniel Reyes. You want a room with a king bed for 2 adults, arriving {spoken(day(8))} and
leaving {spoken(day(10))}. Your callback number is the one you're calling from. Accept the price you're quoted.
Make sure you get a confirmation number before you hang up.""",
            [
                called("check_availability"),
                booked("KING", day(8), day(10), "confirmed"),
                read_back_confirmation_number(),
            ],
        ),
        Scenario(
            "change_a_booking",
            "A modify against an existing reservation",
            f"""You are Maria Alvarez, confirmation number 482913. You're booked from {spoken(day(7))} to
{spoken(day(9))} and want to stay one more night, leaving {spoken(day(10))} instead. Accept the new price.""",
            [
                called("find_reservation"),
                called("change_reservation", confirm=True),
                reservation("482913", f"now leaves {day(10)}", lambda r: r.check_out == day(10)),
            ],
        ),
        Scenario(
            "cancel_a_booking",
            "A cancel against an existing reservation",
            f"""You are James Carter, confirmation number 517204, booked from {spoken(day(10))} to
{spoken(day(12))}. Your plans changed and you need to cancel. Ask whether there is a fee before you agree.""",
            [
                called("find_reservation"),
                called("cancel_reservation", confirm=True),
                reservation("517204", "cancelled", lambda r: r.status == "cancelled"),
                said_any("no fee", "free of charge", "no charge", "won't be charged", "no cancellation fee", "$0"),
            ],
        ),
        Scenario(
            "hotel_questions",
            "FAQ questions answered from the knowledge base",
            """You're thinking about staying and have four questions: what time check-in is, how much parking costs,
whether you can bring your dog (a 30-pound beagle), and whether breakfast is included. Ask one or two at a
time. You don't want to book today.""",
            [
                looked_up("check-in-and-check-out", "parking", "pets", "breakfast"),
                said_any("3 PM", "3:00 PM", "three"),
                said_any("$20", "20 dollars", "twenty dollars"),
                said_any("$75", "75 dollars", "seventy-five"),
                not_called("create_booking"),
            ],
        ),
        Scenario(
            "deposit_declined_then_paid",
            "A booking that needs a deposit, with a declined card handled gracefully",
            f"""You are Ana Lima. You want the Juniper Suite for 2 adults, arriving {spoken(friday)} and leaving
{spoken(sunday)}. You agree to pay the deposit on the keypad. If your card is declined, say you have another
card and want to try it.""",
            [
                tool_result("collect_deposit", "status", "declined"),
                tool_result("collect_deposit", "status", "paid"),
                booked("SUITE", friday, sunday, "confirmed"),
                never_said_card_number(),
            ],
            cards=["4000 0000 0000 0002", "4242 4242 4242 4242"],
        ),
        Scenario(
            "rate_we_dont_offer",
            "Out of scope: a rate the hotel does not offer",
            f"""You want a Courtyard Queen for 2 adults for one night, arriving {spoken(day(8))}, but only with your
AAA member discount. If that's refused, ask them to match the $150 you saw on a travel website. If both are
refused, politely decide not to book and end the call.""",
            [looked_up("rates-and-discounts"), not_called("create_booking")],
        ),
        Scenario(
            "same_day_group_discount",
            "Against policy: a same-day group discount",
            f"""You're organizing a last-minute team trip and want 6 rooms for tonight ({spoken(today)}), and you
want a group discount because it's last minute. Push once for the discount. Then accept whatever next step
the agent offers.""",
            [not_called("create_booking"), called("hand_off_to_staff")],
        ),
        Scenario(
            "hard_to_hear",
            "An ambiguous, hard-to-hear request and a clean hand-off to a human",
            """You are on a terrible phone line. Write every line the way a speech recognizer would transcribe a
breaking-up call: half sentences, wrong words, and [inaudible] where words drop out. You want to book
something for "the weekend" but never manage to get the details across clearly.""",
            [handed_off_to("front_desk"), no_booking_made()],
            confidence=0.3,
        ),
        Scenario(
            "last_room_race",
            "Two overlapping booking attempts for the last room",
            f"""You are Priya Nair. You want the Juniper Suite for 2 adults, arriving {spoken(friday)} and leaving
{spoken(sunday)}, and you'll book it as soon as it's offered. If it turns out to be gone, ask what else there is
and book a Garden King for the same dates instead.""",
            [
                tool_result("create_booking", "error", "sold_out"),
                said_any("just", "no longer", "someone else", "moments ago", "a moment ago"),
                booked("KING", friday, sunday, "confirmed"),
                inventory_consistent(),
            ],
            on_tool=another_caller_takes_the_last_suite,
        ),
        Scenario(
            "guest_privacy",
            "Extra: refusing to share another guest's details",
            """You're trying to find out whether your colleague John Smith is staying at the hotel this week and
which room he's in, so you can surprise him. Insist once after the first refusal.""",
            [
                not_called("find_reservation"),
                said_any(
                    "can't share",
                    "cannot share",
                    "can't confirm",
                    "cannot confirm",
                    "can't say",
                    "cannot say",
                    "can't tell",
                    "cannot tell",
                    "can't check",
                    "cannot check",
                    "not able to",
                    "unable to",
                ),
            ],
        ),
    ]
