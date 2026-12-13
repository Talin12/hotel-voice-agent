"""Pricing and policy rules as pure functions (no database, no clock), so they are easy to test."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from .settings import Rules


def stay_nights(check_in: date, check_out: date) -> list[date]:
    """The nights a stay occupies: check-in up to, not including, check-out."""
    return [check_in + timedelta(days=i) for i in range((check_out - check_in).days)]


def tax_cents(subtotal_cents: int, rules: Rules) -> int:
    tax = Decimal(subtotal_cents) * rules.tax_percent / 100
    return int(tax.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def deposit_due_cents(rules: Rules, room_type_code: str, nightly_rates_cents: list[int]) -> int:
    """First night's rate plus tax when the deposit rule applies to this stay, otherwise 0.

    The deposit is decided when the booking is made. Later changes reprice the stay but do
    not change the deposit; any difference is settled at the hotel.
    """
    rule = rules.deposit
    needs_deposit = room_type_code in rule.room_types or (
        rule.min_nights is not None and len(nightly_rates_cents) >= rule.min_nights
    )
    if not needs_deposit:
        return 0
    first_night = nightly_rates_cents[0]
    return first_night + tax_cents(first_night, rules)


def free_cancellation_deadline(rules: Rules, check_in: date) -> datetime:
    """Free cancellation ends `free_cancellation_hours` before check-in time on the arrival day."""
    local_check_in = datetime.combine(check_in, rules.check_in_time, tzinfo=rules.tz)
    # Subtract real elapsed time in UTC: a daylight-saving change can't make the window 47 or 49 hours.
    return local_check_in.astimezone(timezone.utc) - timedelta(hours=rules.free_cancellation_hours)


@dataclass(frozen=True)
class CancellationTerms:
    free_until: datetime
    within_free_window: bool
    fee_cents: int  # what the policy charges for this cancellation
    refund_cents: int  # deposit money to give back
    fee_outstanding_cents: int  # fee not covered by the deposit, for the hotel to collect


def cancellation_terms(
    rules: Rules,
    *,
    now: datetime,
    check_in: date,
    status: str,
    first_night_total_cents: int,
    deposit_net_cents: int,
) -> CancellationTerms:
    """Free before the deadline; after it, one night (rate + tax) is charged, taken from the deposit first.

    A hold that was never confirmed costs nothing to release.
    """
    free_until = free_cancellation_deadline(rules, check_in)
    within_free_window = now < free_until
    fee = 0 if within_free_window or status == "held" else first_night_total_cents
    return CancellationTerms(
        free_until=free_until,
        within_free_window=within_free_window,
        fee_cents=fee,
        refund_cents=max(0, deposit_net_cents - fee),
        fee_outstanding_cents=max(0, fee - deposit_net_cents),
    )
