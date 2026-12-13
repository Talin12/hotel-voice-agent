"""Deposits and refunds: the money flows the model triggers with a single tool call.

The order is fixed in code, not left to the model:

1. The reservation is already 'held', so it owns the room: the race for the room is settled
   before any money moves.
2. The amount must equal what the PMS says is due, and what the agent told the caller.
3. The card is captured on the secure channel; only a token comes back.
4. The charge carries an idempotency key unique to this attempt. If the gateway doesn't answer
   in time the outcome is unknown, so we look the charge up by its key instead of charging again.
5. Every outcome, declines included, is recorded in the PMS. A successful deposit confirms the
   booking there.
6. If the money moved but the room is gone (the hold lapsed and the room sold), the deposit is
   refunded straight away.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from .channel import CapturedCard, Channel
from .clients import PaymentsClient, PMSClient, ServiceError, ServiceUnavailable
from .config import PropertyConfig
from .formatting import local_time, money, parse_money, spaced_digits
from .handoff import Handoff
from .session import CallSession

# Declines a caller can fix by re-entering the same card; for the rest, don't speculate.
FIXABLE_DECLINES = {"expired_card", "incorrect_cvc"}


class PaymentPending(Exception):
    """No final answer from the gateway in time. The charge may still succeed."""


class PaymentNotSent(Exception):
    """The gateway confirms it never received the charge: the card was not charged."""


class RefundFailed(Exception):
    pass


class PaymentDesk:
    def __init__(
        self,
        *,
        config: PropertyConfig,
        pms: PMSClient,
        payments: PaymentsClient,
        channel: Channel,
        handoff: Handoff,
        session: CallSession,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.pms = pms
        self.payments = payments
        self.channel = channel
        self.handoff = handoff
        self.session = session
        self.sleep = sleep
        self.monotonic = monotonic

    # ------------------------------------------------------------------ deposits

    def collect_deposit(self, confirmation_number: str, amount_quoted: str) -> dict:
        reservation = self.pms.get_reservation(confirmation_number)
        due = reservation["deposit_due_cents"] - reservation["deposit_paid_cents"]
        status = reservation["status"]
        if status == "confirmed" and due <= 0:
            return {"status": "already_paid", "confirmation_number": confirmation_number}
        if status == "expired":
            return {
                "error": "hold_expired",
                "message": "The hold on this booking ran out before payment. Check availability again and, "
                "if the caller still wants the room, make a new booking.",
            }
        if status != "held":
            return {"error": "not_payable", "message": f"This booking is {status}, so no deposit can be taken."}
        if parse_money(amount_quoted) != due:
            return {
                "error": "amount_mismatch",
                "deposit_due": money(due),
                "message": "That isn't the amount due. Tell the caller the correct deposit and ask again first.",
            }
        limit = self.config.permissions.max_deposit_attempts
        if self.session.deposit_attempts[confirmation_number] >= limit:
            return {"error": "too_many_attempts", "message": f"{limit} cards were declined; don't try another."}

        card = self.channel.capture_card(money(due))
        if card is None:
            return {"status": "card_not_entered", "message": "The caller didn't finish entering a card."}
        self.session.deposit_attempts[confirmation_number] += 1
        attempt = self.session.deposit_attempts[confirmation_number]
        key = f"{self.session.call_id}:{confirmation_number}:deposit:{attempt}"
        self.session.log("deposit_attempt", confirmation_number=confirmation_number, attempt=attempt,
                         amount_cents=due, card=f"{card.brand} {card.last4}", idempotency_key=key)  # fmt: skip

        try:
            charge = self._charge(due, card, confirmation_number, key)
        except PaymentPending:
            ticket = self.handoff.create_ticket(
                self.session, self.handoff.default_department, "deposit still processing",
                f"Deposit of {money(due)} for booking {confirmation_number} was still processing at the end of "
                f"the call (idempotency key {key}). Confirm the booking once it settles.", None,
            )  # fmt: skip
            return {
                "status": "payment_pending",
                "ticket": ticket,
                "message": "The payment hasn't finished processing. Tell the caller they won't be charged twice "
                "and the hotel will confirm the booking with them, then hand off.",
            }
        except PaymentNotSent:
            return {
                "status": "payment_unavailable",
                "message": "The payment system can't be reached and the card was not charged. Offer to try again "
                "in a moment, or to have the reservations office call back.",
            }

        try:
            updated = self.pms.record_payment(confirmation_number, _deposit_record(charge, card, due))
        except ServiceError as exc:
            if charge["status"] != "succeeded":
                raise
            if exc.code in ("hold_expired", "reservation_cancelled"):
                self._refund_charge(confirmation_number, charge["id"], card, due, "room no longer held")
                return {
                    "status": "room_no_longer_available",
                    "refunded": money(due),
                    "message": "The hold ran out while the caller was paying and someone else booked the room. "
                    "The deposit was refunded in full. Apologize and offer to check availability again.",
                }
            ticket = self.handoff.create_ticket(
                self.session, self.handoff.default_department, "deposit not recorded",
                f"Charge {charge['id']} of {money(due)} succeeded for booking {confirmation_number}, but the PMS "
                f"didn't record it ({exc.code}). Record it and confirm the booking.", None,
            )  # fmt: skip
            return {
                "status": "paid_not_yet_confirmed",
                "ticket": ticket,
                "message": "The deposit went through, but the booking system didn't confirm it. Tell the caller "
                "the payment is safe and the front desk will confirm the booking, then hand off.",
            }

        if charge["status"] == "declined":
            reason = charge["decline_code"]
            return {
                "status": "declined",
                "reason": reason,
                "caller_can_fix": reason in FIXABLE_DECLINES,
                "attempts_left": limit - attempt,
                "room_held_until": local_time(updated["hold_expires_at"], self.config.property.tz),
            }
        return {
            "status": "paid",
            "booking": updated["status"],
            "confirmation_number": confirmation_number,
            "say_confirmation_number": spaced_digits(confirmation_number),
            "amount": money(due),
            "card": f"{card.brand.title()} ending {card.last4}",
            "receipt": charge["receipt_id"],
        }

    def _charge(self, amount: int, card: CapturedCard, reference: str, key: str) -> dict:
        settings = self.config.services
        try:
            return self.payments.charge(amount, card.token, reference, key, timeout=settings.payment_timeout_seconds)
        except ServiceUnavailable as exc:  # includes timeouts: the outcome is unknown, not failed
            self.session.log("payment_outcome_unknown", idempotency_key=key, error=exc.code)

        self.channel.say("Thanks for bearing with me, the payment is still going through.")
        deadline = self.monotonic() + settings.payment_reconcile_seconds
        never_received = False
        while True:
            try:
                found = self.payments.find_charge(key)
            except ServiceUnavailable:
                found, never_received = None, False  # we can't tell either way
            else:
                if found is None:
                    # The gateway never got the charge, so sending it again with the same key is safe.
                    never_received = True
                    try:
                        return self.payments.charge(
                            amount, card.token, reference, key, timeout=settings.payment_timeout_seconds
                        )
                    except ServiceUnavailable:
                        pass
                elif found["status"] != "processing":
                    self.session.log("payment_reconciled", idempotency_key=key, status=found["status"])
                    return found
            if self.monotonic() >= deadline:
                raise PaymentNotSent() if never_received else PaymentPending()
            self.sleep(1.0)

    # ------------------------------------------------------------------ refunds

    def refund_deposit(self, reservation: dict, amount_cents: int, reason: str) -> list[str]:
        """Refund `amount_cents` of the reservation's deposits, recording each refund in the PMS.
        Returns the cards refunded, such as ['Visa ending 4242']."""
        remaining, cards = amount_cents, []
        for payment in reservation["payments"]:
            if remaining <= 0:
                break
            if payment["kind"] != "deposit" or payment["status"] != "succeeded":
                continue
            card = CapturedCard(token="", brand=payment["card_brand"] or "card", last4=payment["card_last4"] or "")
            amount = min(remaining, payment["amount_cents"])
            self._refund_charge(reservation["confirmation_number"], payment["gateway_reference"], card, amount, reason)
            remaining -= amount
            cards.append(f"{card.brand.title()} ending {card.last4}")
        if remaining > 0:
            raise RefundFailed(f"{money(remaining)} could not be matched to a deposit charge")
        return cards

    def _refund_charge(self, confirmation_number: str, charge_id: str, card: CapturedCard, amount: int, reason: str):
        try:
            refund = self.payments.refund(
                charge_id, amount, idempotency_key=f"refund:{confirmation_number}:{charge_id}:{amount}", reason=reason
            )
        except ServiceError as exc:
            raise RefundFailed(f"gateway refused the refund of {charge_id}: {exc.code}") from exc
        self.pms.record_payment(
            confirmation_number,
            {
                "kind": "refund",
                "status": "succeeded",
                "amount_cents": refund["amount_cents"],
                "gateway_reference": refund["id"],
                "receipt_id": refund["receipt_id"],
                "card_brand": card.brand,
                "card_last4": card.last4 or None,
            },
        )
        self.session.log("refund", confirmation_number=confirmation_number, charge_id=charge_id, amount_cents=amount)
        return refund


def _deposit_record(charge: dict, card: CapturedCard, amount: int) -> dict:
    return {
        "kind": "deposit",
        "status": "succeeded" if charge["status"] == "succeeded" else "declined",
        "amount_cents": amount,
        "gateway_reference": charge["id"],
        "receipt_id": charge.get("receipt_id"),
        "decline_code": charge.get("decline_code"),
        "card_brand": card.brand,
        "card_last4": card.last4,
    }
