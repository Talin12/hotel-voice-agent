"""The tool layer: what the model can do, and the guards it can't talk its way around.

These run the real PMS and gateway in-process, with the real hotel config and knowledge base.
TODAY is Monday 4 January 2027, 10 AM at the hotel; day(7) is the following Monday.
"""

import json

import httpx
from fastapi.testclient import TestClient

from agent.clients import PaymentsClient, PMSClient, ServiceTimeout
from payments.app import create_app as create_payments_app
from payments.db import connection as payments_db
from pms.models import CancelReservationRequest
from tests.agent_env import build_env
from tests.helpers import booked, booking, day, limit_rooms, payment


def book_suite(env, check_in=7):
    return env.run(
        "create_booking",
        room_type="SUITE",
        check_in=day(check_in).isoformat(),
        check_out=day(check_in + 2).isoformat(),
        adults=2,
        first_name="Ana",
        last_name="Lima",
    )


def pay(env, number, amount="$435.68"):
    return env.run("collect_deposit", confirmation_number=number, amount=amount)


def charges(gateway):
    with payments_db(gateway.db_path) as conn:
        query = "SELECT idempotency_key, status, amount_cents, refunded_cents FROM charges ORDER BY rowid"
        return [dict(row) for row in conn.execute(query)]


# ---------------------------------------------------------------- knowledge and availability


def test_lookup_returns_facts_only_for_known_sections(env):
    result = env.run("lookup_hotel_info", section_ids=["pets"])
    assert "$75 cleaning fee per stay" in result["sections"][0]["facts"]
    assert env.run("lookup_hotel_info", section_ids=["rooftop-pool"])["error"] == "unknown_section"


def test_availability_is_phrased_for_speech(env):
    result = env.run("check_availability", check_in=day(4).isoformat(), check_out=day(6).isoformat(), adults=3)
    assert result["check_in"] == "Friday, January 8" and result["nights"] == 2
    options = {o["room_type"]: o for o in result["options"]}
    assert set(options) == {"DOUBLE", "SUITE"}  # the other rooms sleep only 2
    assert options["DOUBLE"]["total_with_tax"] == "$647.36"
    assert options["SUITE"]["deposit"] == "$502.88 due when booking (first night plus tax)"
    assert "Courtyard Queen: sleeps only 2" in result["unavailable"]


# ---------------------------------------------------------------- booking


def test_a_repeated_booking_call_books_once(env, pms):
    details = {
        "room_type": "QUEEN",
        "check_in": day(7).isoformat(),
        "check_out": day(9).isoformat(),
        "adults": 2,
        "first_name": "Ana",
        "last_name": "Lima",
    }
    first, second = env.run("create_booking", **details), env.run("create_booking", **details)
    assert first["status"] == "confirmed" and second["confirmation_number"] == first["confirmation_number"]
    assert first["say_confirmation_number"].count(",") == 1
    assert booked(pms, "QUEEN", 7) == 1


def test_a_second_identical_room_is_booked_only_when_asked_for(env, pms):
    details = {"room_type": "DOUBLE", "check_in": day(7).isoformat(), "check_out": day(8).isoformat(), "adults": 3,
               "first_name": "Dana", "last_name": "Reyes"}  # fmt: skip
    first = env.run("create_booking", **details)
    again = env.run("create_booking", **details)  # the model repeating itself: nothing new is booked
    extra = env.run("create_booking", **details, another_room=True)  # the caller wants a second room
    assert first["status"] == "confirmed" and again["status"] == "already_booked_on_this_call"
    assert again["confirmation_number"] == first["confirmation_number"] and "another_room" in again["message"]
    assert extra["status"] == "confirmed" and extra["confirmation_number"] != first["confirmation_number"]
    assert booked(pms, "DOUBLE", 7) == 2


def test_rebooking_after_a_cancellation_on_the_same_call_books_a_new_room(env, pms):
    first = book_suite(env)
    pms.cancel_reservation(first["confirmation_number"], CancelReservationRequest(), dry_run=False)
    again = book_suite(env)  # same details, same call: the old key would only return the cancelled booking
    assert again["status"] == "held_for_deposit" and again["confirmation_number"] != first["confirmation_number"]
    assert booked(pms, "SUITE", 7) == 1


def test_the_agent_books_at_most_four_rooms_per_call(env):
    def book(last_name):
        stay = {"check_in": day(7).isoformat(), "check_out": day(8).isoformat()}
        return env.run("create_booking", room_type="QUEEN", adults=1, first_name="Guest", last_name=last_name, **stay)

    assert all(book(f"Number{n}")["status"] == "confirmed" for n in range(4))
    assert book("Number5")["error"] == "group_booking"


def test_a_room_taken_mid_call_comes_back_with_alternatives(env, pms):
    limit_rooms(pms, "SUITE", 7, 8, total=0)
    result = book_suite(env)
    assert result["error"] == "sold_out"
    assert result["unavailable_nights"] == ["Monday, January 11", "Tuesday, January 12"]
    assert result["alternatives"] and all(o["room_type"] != "SUITE" for o in result["alternatives"])


def test_bad_input_is_explained_to_the_model(env):
    result = env.run(
        "create_booking", room_type="QUEEN", check_in="next friday", check_out=day(9).isoformat(), adults=2,
        first_name="Ana",
    )  # fmt: skip
    assert result["error"] == "invalid_input"
    assert {problem.split(":")[0] for problem in result["problems"]} == {"check_in", "last_name"}


def test_a_pms_outage_is_reported_not_raised(env):
    env.toolbox.pms = PMSClient("pms", httpx.Client(base_url="http://127.0.0.1:9", timeout=0.5))  # nothing there
    result = env.run("check_availability", check_in=day(7).isoformat(), check_out=day(9).isoformat(), adults=2)
    assert result["error"] == "system_unavailable"


# ---------------------------------------------------------------- deposits


def test_a_declined_card_keeps_the_hold_and_a_second_card_confirms(env, gateway, pms):
    held = book_suite(env)
    assert held["status"] == "held_for_deposit" and held["deposit"] == "$435.68"
    assert "say_confirmation_number" not in held  # not until the deposit is paid
    env.channel.cards = ["4000 0000 0000 0002", "4242 4242 4242 4242"]

    declined = pay(env, held["confirmation_number"])
    assert declined["status"] == "declined" and declined["attempts_left"] == 2 and not declined["caller_can_fix"]
    paid = pay(env, held["confirmation_number"], amount="435.68")
    assert paid["status"] == "paid" and paid["booking"] == "confirmed" and paid["card"] == "Visa ending 4242"

    assert [c["idempotency_key"].rsplit(":", 1)[1] for c in charges(gateway)] == ["1", "2"]  # a key per attempt
    payments = pms.get_reservation(held["confirmation_number"]).payments
    assert [p.status for p in payments] == ["declined", "succeeded"]


def test_no_card_is_taken_for_a_different_amount(env, gateway):
    held = book_suite(env)
    env.channel.cards = ["4242 4242 4242 4242"]
    result = pay(env, held["confirmation_number"], amount="$400")
    assert result["error"] == "amount_mismatch" and result["deposit_due"] == "$435.68"
    assert env.channel.cards and charges(gateway) == []  # the keypad never opened


def test_deposits_only_for_bookings_made_on_this_call(env, pms):
    other = pms.create_reservation(booking("SUITE"))
    assert pay(env, other.confirmation_number)["error"] == "not_allowed"


def test_three_declines_end_the_attempts(env):
    held = book_suite(env)
    env.channel.cards = ["4000 0000 0000 0002"] * 4
    for _ in range(3):
        assert pay(env, held["confirmation_number"])["status"] == "declined"
    assert pay(env, held["confirmation_number"])["error"] == "too_many_attempts"


class LosesFirstResponse(PaymentsClient):
    """The charge reaches the gateway and succeeds, but the first response is lost on the way back."""

    lost = False

    def charge(self, *args, **kwargs):
        result = super().charge(*args, **kwargs)
        if not self.lost:
            self.lost = True
            raise ServiceTimeout("payments", "timeout", "no answer in time")
        return result


def test_a_timed_out_charge_is_looked_up_not_charged_twice(pms, gateway, clock, tmp_path):
    client = LosesFirstResponse("payments", TestClient(create_payments_app(gateway)))
    env = build_env(pms, gateway, clock, tmp_path, payments_client=client)
    held = book_suite(env)
    env.channel.cards = ["4242 4242 4242 4242"]

    assert pay(env, held["confirmation_number"])["status"] == "paid"
    assert len(charges(gateway)) == 1
    assert any("still going through" in line for line in env.channel.said)
    assert any(event["event"] == "payment_reconciled" for event in env.session.events)


class NeverSettles(PaymentsClient):
    def charge(self, *args, **kwargs):
        raise ServiceTimeout("payments", "timeout", "no answer in time")

    def find_charge(self, idempotency_key):
        return {"status": "processing"}


def test_a_charge_that_never_settles_goes_to_staff(pms, gateway, clock, tmp_path):
    client = NeverSettles("payments", TestClient(create_payments_app(gateway)))
    env = build_env(pms, gateway, clock, tmp_path, payments_client=client)
    env.toolbox.desk.monotonic = iter([0, 5, 100]).__next__  # the reconcile budget runs out
    held = book_suite(env)
    env.channel.cards = ["4242 4242 4242 4242"]

    result = pay(env, held["confirmation_number"])
    assert result["status"] == "payment_pending" and result["ticket"].startswith("T-")
    assert pms.get_reservation(held["confirmation_number"]).status == "held"  # not confirmed on a guess


def test_a_room_lost_while_paying_is_refunded(env, pms, gateway, clock):
    limit_rooms(pms, "SUITE", 7, 8, total=1)
    held = book_suite(env)

    def caller_takes_eleven_minutes():  # the hold lapses and someone else books the suite
        clock.advance(minutes=11)
        pms.create_reservation(booking("SUITE", last_name="Quicker"))

    env.channel.before_card_returns = caller_takes_eleven_minutes
    env.channel.cards = ["4242 4242 4242 4242"]
    result = pay(env, held["confirmation_number"])
    assert result["status"] == "room_no_longer_available" and result["refunded"] == "$435.68"
    [charge] = charges(gateway)
    assert charge["refunded_cents"] == charge["amount_cents"] == 43568
    reservation = pms.get_reservation(held["confirmation_number"])
    assert reservation.status == "expired" and reservation.refunded_cents == reservation.deposit_paid_cents


# ---------------------------------------------------------------- existing reservations


def existing(pms, check_in=7, last_name="Alvarez"):
    return pms.create_reservation(booking("KING", check_in=check_in, nights=2, last_name=last_name))


def test_finding_a_booking_needs_the_right_last_name(env, pms):
    number = existing(pms).confirmation_number
    miss = env.run("find_reservation", last_name="Alvares", confirmation_number=number)
    assert miss["found"] is False and miss["attempts_left"] == 2
    hit = env.run("find_reservation", last_name="ALVAREZ", confirmation_number=f" {number} ")
    assert hit["found"] and hit["changes_by_phone"].startswith("yes")


def test_caller_id_finds_a_booking_without_the_number(env, pms):
    number = existing(pms).confirmation_number
    assert env.run("find_reservation", last_name="Alvarez")["confirmation_number"] == number


def test_lookups_stop_after_three_misses(env, pms):
    existing(pms)
    for _ in range(3):
        env.run("find_reservation", last_name="Nobody", confirmation_number="111111")
    assert env.run("find_reservation", last_name="Alvarez")["error"] == "too_many_attempts"


def test_a_change_needs_verification_then_the_exact_quote_the_caller_heard(env, pms):
    number = existing(pms).confirmation_number
    change = {"confirmation_number": number, "check_in": day(8).isoformat(), "check_out": day(10).isoformat()}
    assert env.run("change_reservation", confirm=False, **change)["error"] == "not_verified"
    env.run("find_reservation", last_name="Alvarez", confirmation_number=number)
    assert env.run("change_reservation", confirm=True, **change)["error"] == "not_quoted"

    quote = env.run("change_reservation", confirm=False, **change)
    assert quote["check_in"] == "Tuesday, January 12" and quote["difference"] == "$0.00"
    something_else = change | {"check_out": day(11).isoformat()}
    assert env.run("change_reservation", confirm=True, **something_else)["error"] == "not_quoted"

    done = env.run("change_reservation", confirm=True, **change)
    assert done["changed"] and done["check_out"] == "Thursday, January 14"
    assert [booked(pms, "KING", n) for n in (7, 8, 9)] == [0, 1, 1]


def test_changes_inside_the_deadline_go_to_the_front_desk(env, pms):
    number = existing(pms, check_in=1).confirmation_number  # tomorrow: inside the 48 hours
    env.run("find_reservation", last_name="Alvarez", confirmation_number=number)
    assert (
        env.run("change_reservation", confirmation_number=number, confirm=False, adults=1)["error"]
        == "handoff_required"
    )
    assert env.run("cancel_reservation", confirmation_number=number, confirm=False)["error"] == "handoff_required"


def test_cancelling_refunds_the_deposit_through_the_gateway(env, pms, gateway):
    number = book_suite(env)["confirmation_number"]
    env.channel.cards = ["4242 4242 4242 4242"]
    pay(env, number)

    quote = env.run("cancel_reservation", confirmation_number=number, confirm=False)
    assert quote["fee"] == "$0.00" and quote["refund"].startswith("$435.68 back")
    done = env.run("cancel_reservation", confirmation_number=number, confirm=True)
    assert done["cancelled"] and done["refund"] == "$435.68 refunded to the Visa ending 4242"
    assert charges(gateway)[0]["refunded_cents"] == 43568
    assert pms.get_reservation(number).refunded_cents == 43568


def test_a_refund_the_gateway_refuses_becomes_a_ticket(env, pms):
    reservation = pms.create_reservation(booking("SUITE", last_name="Okafor"))
    number = reservation.confirmation_number
    pms.record_payment(number, payment(amount=reservation.deposit_due_cents, ref="seed-unknown-charge"))
    env.run("find_reservation", last_name="Okafor", confirmation_number=number)
    env.run("cancel_reservation", confirmation_number=number, confirm=False)
    done = env.run("cancel_reservation", confirmation_number=number, confirm=True)
    assert done["cancelled"] and done["refund"].endswith("the reservations office will process it")
    assert done["ticket"].startswith("T-")


def test_an_unpaid_hold_can_always_be_released(env):
    number = book_suite(env, check_in=1)["confirmation_number"]  # inside 48 hours, deposit never paid
    env.run("cancel_reservation", confirmation_number=number, confirm=False)
    assert env.run("cancel_reservation", confirmation_number=number, confirm=True)["cancelled"]


# ---------------------------------------------------------------- hand-offs


def test_a_hand_off_transfers_when_the_department_is_open(env):
    result = env.run(
        "hand_off_to_staff", department="reservations_office", reason="group booking", summary="Six rooms in March"
    )
    assert result == {"status": "transferring", "to": "the reservations office"}
    assert env.session.ended and env.channel.transfers[0][1] == "+1 707 555 0101"


def test_a_hand_off_takes_a_message_when_the_department_is_closed(pms, gateway, clock, tmp_path):
    clock.advance(days=5)  # Saturday: the reservations office is closed
    env = build_env(pms, gateway, clock, tmp_path)
    result = env.run(
        "hand_off_to_staff", department="reservations_office", reason="group booking", summary="Six rooms in March"
    )
    assert result["status"] == "message_taken" and result["they_open"] == "Monday at 9 AM"
    assert not env.session.ended
    ticket = json.loads((tmp_path / "tickets.jsonl").read_text().splitlines()[-1])
    assert ticket["department"] == "reservations_office" and ticket["callback_number"] == "+1 707 555 0199"


def test_nothing_is_committed_on_a_turn_that_was_heard_unclearly(env, pms):
    env.session.unclear_streak = 1  # the recognizer flagged the caller's last turn
    details = {"room_type": "KING", "check_in": day(7).isoformat(), "check_out": day(9).isoformat(), "adults": 2,
               "first_name": "Karen", "last_name": "Halvorsen"}  # fmt: skip
    assert env.run("create_booking", **details)["error"] == "line_unclear"
    assert booked(pms, "KING", 7) == 0

    env.session.unclear_streak = 0  # a clearly heard yes
    assert env.run("create_booking", **details)["status"] == "confirmed"
