from datetime import date, datetime, timedelta, timezone

from pms import policy


def test_tax_rounds_half_up_to_the_cent(hotel):
    assert policy.tax_cents(18900, hotel.rules) == 2268  # 12% of $189.00
    assert policy.tax_cents(12345, hotel.rules) == 1481  # 1481.4 cents
    assert policy.tax_cents(12355, hotel.rules) == 1483  # 1482.6 cents


def test_deposit_applies_to_suites_and_stays_of_three_nights_or_more(hotel):
    rules = hotel.rules
    assert policy.deposit_due_cents(rules, "QUEEN", [18900, 18900]) == 0
    assert policy.deposit_due_cents(rules, "QUEEN", [18900, 18900, 22900]) == 18900 + 2268  # first night + tax
    assert policy.deposit_due_cents(rules, "SUITE", [44900]) == 44900 + 5388


def test_free_cancellation_ends_48_hours_before_check_in_time(hotel):
    # 3 PM Pacific Standard Time on Jan 20 is 23:00 UTC; the window closes 48 hours earlier.
    deadline = policy.free_cancellation_deadline(hotel.rules, date(2027, 1, 20))
    assert deadline == datetime(2027, 1, 18, 23, 0, tzinfo=timezone.utc)


def test_cancellation_window_is_48_real_hours_across_daylight_saving(hotel):
    # California springs forward on Sunday 14 March 2027.
    deadline = policy.free_cancellation_deadline(hotel.rules, date(2027, 3, 15))
    check_in = datetime(2027, 3, 15, 15, 0, tzinfo=hotel.rules.tz)
    assert check_in - deadline == timedelta(hours=48)
    assert deadline.astimezone(hotel.rules.tz).hour == 14  # 2 PM on the wall clock, not 3 PM


def test_cancellation_terms_before_and_after_the_deadline(hotel):
    check_in = date(2027, 1, 20)
    free_until = policy.free_cancellation_deadline(hotel.rules, check_in)

    def terms(now, status="confirmed", deposit=21168):
        result = policy.cancellation_terms(
            hotel.rules,
            now=now,
            check_in=check_in,
            status=status,
            first_night_total_cents=21168,
            deposit_net_cents=deposit,
        )
        return result.fee_cents, result.refund_cents, result.fee_outstanding_cents

    assert terms(free_until - timedelta(minutes=1)) == (0, 21168, 0)  # free: full refund
    assert terms(free_until) == (21168, 0, 0)  # late: deposit covers the fee
    assert terms(free_until, deposit=0) == (21168, 0, 21168)  # late, no deposit: fee owed
    assert terms(free_until, status="held", deposit=0) == (0, 0, 0)  # an unpaid hold costs nothing
