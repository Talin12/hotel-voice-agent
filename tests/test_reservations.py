from datetime import timedelta

import pytest

from pms.errors import PMSError
from pms.models import CancelReservationRequest, ModifyReservationRequest
from tests.helpers import booked, booking, day, limit_rooms, payment

# TODAY is Monday 4 Jan 2027: day(4) is a Friday, day(7) a Monday. QUEEN is $189 weekdays, $229 Fri/Sat.


# ---------------------------------------------------------------- availability


def test_availability_prices_each_room_type_for_the_stay(pms):
    result = pms.check_availability(day(4), day(6), adults=2)  # Friday and Saturday nights
    queen = next(o for o in result.options if o.room_type_code == "QUEEN")
    assert [n.rate_cents for n in queen.nightly_rates] == [22900, 22900]
    assert (queen.subtotal_cents, queen.tax_cents, queen.total_cents) == (45800, 5496, 51296)
    assert queen.available_rooms == 8 and queen.deposit_required_cents == 0
    suite = next(o for o in result.options if o.room_type_code == "SUITE")
    assert suite.deposit_required_cents == 44900 + 5388  # first night + tax
    assert [o.total_cents for o in result.options] == sorted(o.total_cents for o in result.options)


def test_availability_flags_parties_a_room_cannot_hold(pms):
    result = pms.check_availability(day(7), day(9), adults=3)
    assert {o.room_type_code: o.fits_party for o in result.options} == {
        "QUEEN": False,
        "KING": False,
        "DOUBLE": True,
        "SUITE": True,
    }


@pytest.mark.parametrize(
    ("check_in", "check_out", "code"),
    [
        (-1, 1, "invalid_dates"),  # starts in the past
        (5, 5, "invalid_dates"),  # zero nights
        (1, 16, "stay_too_long"),  # 15 nights
        (25, 31, "outside_booking_window"),  # inventory ends after night 29
    ],
)
def test_rejects_stays_it_cannot_sell(pms, check_in, check_out, code):
    with pytest.raises(PMSError) as error:
        pms.check_availability(day(check_in), day(check_out), adults=2)
    assert error.value.code == code


# ---------------------------------------------------------------- booking and deposits


def test_booking_without_a_deposit_is_confirmed_and_takes_each_night(pms):
    reservation = pms.create_reservation(booking("QUEEN", check_in=7, nights=2))
    assert reservation.status == "confirmed"
    assert len(reservation.confirmation_number) == 6 and reservation.confirmation_number.isdigit()
    assert reservation.total_cents == 2 * 18900 + 4536
    assert [booked(pms, "QUEEN", n) for n in (6, 7, 8, 9)] == [0, 1, 1, 0]


def test_suite_is_held_until_the_deposit_is_paid(pms, clock):
    reservation = pms.create_reservation(booking("SUITE", check_in=7, nights=2))
    assert reservation.status == "held"
    assert reservation.deposit_due_cents == 38900 + 4668
    assert reservation.hold_expires_at == clock.now + timedelta(minutes=10)

    declined = pms.record_payment(
        reservation.confirmation_number,
        payment(
            status="declined", amount=reservation.deposit_due_cents, ref="ch_declined", decline_code="card_declined"
        ),
    )
    assert declined.status == "held"  # still holding the room while the caller tries another card

    paid = pms.record_payment(
        reservation.confirmation_number,
        payment(amount=reservation.deposit_due_cents, ref="ch_ok", receipt_id="rcpt_1", card_last4="4242"),
    )
    assert paid.status == "confirmed" and paid.hold_expires_at is None
    assert paid.deposit_paid_cents == reservation.deposit_due_cents
    assert [p.status for p in paid.payments] == ["declined", "succeeded"]


def test_recording_the_same_payment_twice_changes_nothing(pms):
    reservation = pms.create_reservation(booking("SUITE"))
    pms.record_payment(reservation.confirmation_number, payment(amount=reservation.deposit_due_cents, ref="ch_1"))
    again = pms.record_payment(
        reservation.confirmation_number, payment(amount=reservation.deposit_due_cents, ref="ch_1")
    )
    assert again.deposit_paid_cents == reservation.deposit_due_cents
    assert len(again.payments) == 1


def test_an_unpaid_hold_expires_and_frees_the_room(pms, clock):
    limit_rooms(pms, "SUITE", 7, 8, total=1)
    held = pms.create_reservation(booking("SUITE", check_in=7, nights=2))

    def suites_free():
        return pms.check_availability(day(7), day(9), adults=2, room_type_code="SUITE").options[0].available_rooms

    assert suites_free() == 0
    clock.advance(minutes=11)
    assert suites_free() == 1
    assert pms.get_reservation(held.confirmation_number).status == "expired"


def test_a_late_deposit_takes_the_room_back_if_it_is_still_free(pms, clock):
    held = pms.create_reservation(booking("SUITE"))
    clock.advance(minutes=11)
    confirmed = pms.record_payment(held.confirmation_number, payment(amount=held.deposit_due_cents))
    assert confirmed.status == "confirmed"
    assert booked(pms, "SUITE", 7) == 1


def test_a_late_deposit_after_the_room_sold_is_recorded_and_flagged_for_refund(pms, clock):
    limit_rooms(pms, "SUITE", 7, 8, total=1)
    first = pms.create_reservation(booking("SUITE", last_name="First"))
    clock.advance(minutes=11)
    pms.create_reservation(booking("SUITE", last_name="Second"))  # the lapsed hold's room sells again

    with pytest.raises(PMSError) as error:
        pms.record_payment(first.confirmation_number, payment(amount=first.deposit_due_cents, ref="ch_late"))
    assert error.value.code == "hold_expired"
    assert error.value.details["refund_due_cents"] == first.deposit_due_cents
    after = pms.get_reservation(first.confirmation_number)
    assert after.status == "expired"
    assert after.payments[0].gateway_reference == "ch_late"  # the money movement stays on record


def test_a_retry_with_the_same_idempotency_key_books_once(pms):
    first = pms.create_reservation(booking(), idempotency_key="call-42-booking-1")
    retry = pms.create_reservation(booking(), idempotency_key="call-42-booking-1")
    assert retry.confirmation_number == first.confirmation_number
    assert booked(pms, "QUEEN", 7) == 1

    with pytest.raises(PMSError) as error:
        pms.create_reservation(booking(nights=3), idempotency_key="call-42-booking-1")
    assert error.value.code == "idempotency_conflict"


def test_sold_out_names_the_full_nights_and_takes_nothing(pms):
    limit_rooms(pms, "QUEEN", 8, 8, total=1)
    pms.create_reservation(booking(check_in=8, nights=1, last_name="Early"))

    with pytest.raises(PMSError) as error:
        pms.create_reservation(booking(check_in=7, nights=3))
    assert error.value.code == "sold_out"
    assert error.value.details["unavailable_nights"] == [day(8).isoformat()]
    assert [booked(pms, "QUEEN", n) for n in (7, 8, 9)] == [0, 1, 0]  # no half-booked stay


# ---------------------------------------------------------------- changes


def test_a_change_preview_matches_the_change_and_alters_nothing(pms):
    original = pms.create_reservation(booking(check_in=7, nights=2))  # Monday to Wednesday
    change = ModifyReservationRequest(
        check_in=day(4), check_out=day(6), expected_version=original.version
    )  # Fri to Sun

    preview = pms.modify_reservation(original.confirmation_number, change, dry_run=True)
    assert preview.dry_run and preview.new_total_cents == 2 * 22900 + 5496
    assert pms.get_reservation(original.confirmation_number) == original
    assert booked(pms, "QUEEN", 4) == 0

    applied = pms.modify_reservation(original.confirmation_number, change)
    assert applied.new_total_cents == preview.new_total_cents
    assert applied.difference_cents == applied.new_total_cents - original.total_cents
    assert applied.reservation.version == original.version + 1
    assert [booked(pms, "QUEEN", n) for n in (4, 5, 7, 8)] == [1, 1, 0, 0]


def test_a_change_to_unavailable_dates_leaves_the_booking_untouched(pms):
    original = pms.create_reservation(booking(check_in=7, nights=2))
    limit_rooms(pms, "KING", 10, 10, total=0)

    with pytest.raises(PMSError) as error:
        pms.modify_reservation(
            original.confirmation_number,
            ModifyReservationRequest(room_type_code="KING", check_in=day(9), check_out=day(11)),
        )
    assert error.value.code == "sold_out"
    assert error.value.details["unavailable_nights"] == [day(10).isoformat()]
    assert pms.get_reservation(original.confirmation_number) == original
    assert [booked(pms, "QUEEN", n) for n in (7, 8)] == [1, 1]


def test_extending_a_stay_in_the_last_room_works(pms):
    limit_rooms(pms, "SUITE", 7, 9, total=1)
    reservation = pms.create_reservation(booking("SUITE", check_in=7, nights=2))
    pms.record_payment(reservation.confirmation_number, payment(amount=reservation.deposit_due_cents))

    extended = pms.modify_reservation(reservation.confirmation_number, ModifyReservationRequest(check_out=day(10)))
    assert extended.reservation.nights == 3
    assert [booked(pms, "SUITE", n) for n in (7, 8, 9)] == [1, 1, 1]


def test_a_change_based_on_a_stale_read_is_rejected(pms):
    reservation = pms.create_reservation(booking())
    pms.modify_reservation(reservation.confirmation_number, ModifyReservationRequest(special_requests="Late arrival"))

    with pytest.raises(PMSError) as error:
        pms.modify_reservation(
            reservation.confirmation_number, ModifyReservationRequest(adults=1, expected_version=reservation.version)
        )
    assert error.value.code == "version_conflict"
    assert error.value.details["current_version"] == reservation.version + 1


# ---------------------------------------------------------------- cancellations


def test_cancelling_early_refunds_the_deposit_and_frees_the_nights(pms):
    reservation = pms.create_reservation(booking("SUITE"))
    pms.record_payment(reservation.confirmation_number, payment(amount=reservation.deposit_due_cents))

    preview = pms.cancel_reservation(reservation.confirmation_number, CancelReservationRequest(), dry_run=True)
    assert preview.reservation.status == "cancelled" and booked(pms, "SUITE", 7) == 1  # a preview only

    result = pms.cancel_reservation(reservation.confirmation_number, CancelReservationRequest())
    assert result.within_free_window
    assert (result.cancellation_fee_cents, result.refund_due_cents) == (0, reservation.deposit_due_cents)
    assert result.reservation.status == "cancelled"
    assert booked(pms, "SUITE", 7) == 0


def test_cancelling_late_keeps_one_night_from_the_deposit(pms, clock):
    reservation = pms.create_reservation(booking("SUITE", check_in=3, nights=2))
    pms.record_payment(reservation.confirmation_number, payment(amount=reservation.deposit_due_cents))
    clock.now = reservation.free_cancellation_until + timedelta(minutes=1)

    result = pms.cancel_reservation(reservation.confirmation_number, CancelReservationRequest())
    assert not result.within_free_window
    assert (result.cancellation_fee_cents, result.refund_due_cents) == (reservation.deposit_due_cents, 0)


def test_a_reservation_can_only_be_cancelled_once(pms):
    reservation = pms.create_reservation(booking())
    pms.cancel_reservation(reservation.confirmation_number, CancelReservationRequest())
    with pytest.raises(PMSError) as error:
        pms.cancel_reservation(reservation.confirmation_number, CancelReservationRequest())
    assert error.value.code == "not_cancellable"


def test_refunds_cannot_exceed_the_deposit(pms):
    reservation = pms.create_reservation(booking("SUITE"))
    pms.record_payment(reservation.confirmation_number, payment(amount=reservation.deposit_due_cents, ref="ch_1"))
    with pytest.raises(PMSError) as error:
        pms.record_payment(
            reservation.confirmation_number, payment("refund", amount=reservation.deposit_due_cents + 1, ref="re_1")
        )
    assert error.value.code == "refund_exceeds_deposit"


def test_find_reservations_by_last_name_and_phone(pms):
    mine = pms.create_reservation(booking(last_name="Alvarez"))
    found = pms.find_reservations("alvarez", phone="(707) 555-0199")
    assert [r.confirmation_number for r in found] == [mine.confirmation_number]
    assert pms.find_reservations("alvarez", phone="+1 415 555 0100") == []
