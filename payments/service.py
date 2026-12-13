"""Mock payment gateway: card tokens, charges, refunds, and failures on demand.

Two rules for clients, both enforced here:

* Every charge and refund carries an Idempotency-Key. Sending a request again with the same key
  returns the original result and never moves money twice.
* A timeout is not a failure. A slow charge is stored as 'processing' and completes after the
  delay, so a client that gave up waiting must look the charge up by its idempotency key
  (GET /v1/charges?idempotency_key=...) before doing anything else.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import BaseModel

from .cards import SANDBOX_CARDS, luhn_valid
from .db import connection, write_transaction
from .errors import GatewayError
from .models import Charge, ChargeRequest, NextChargeOutcome, Refund, RefundRequest, Token, TokenRequest

# No 0/O or 1/I/L: receipt numbers may be read out on a call.
_ID_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Gateway:
    def __init__(
        self,
        db_path: str | Path,
        *,
        slow_seconds: float = 6.0,
        token_minutes: int = 15,
        clock: Callable[[], datetime] = utc_now,
        sleep: Callable[[float], object] = time.sleep,
    ) -> None:
        self.db_path = db_path
        self.slow_seconds = slow_seconds  # how late the "slow processor" answers
        self.token_minutes = token_minutes
        self.clock = clock
        self.sleep = sleep  # injectable, so a test can hold a slow charge open

    # ------------------------------------------------------------------ cards

    def create_token(self, req: TokenRequest) -> Token:
        """Swap card details for a token. Only sandbox cards are accepted; the number is not stored."""
        number = re.sub(r"[\s-]", "", req.number.get_secret_value())
        if not (number.isdigit() and 12 <= len(number) <= 19 and luhn_valid(number)):
            raise GatewayError("invalid_number", "That card number isn't valid.", 422)
        card = SANDBOX_CARDS.get(number)
        if card is None:
            raise GatewayError(
                "test_cards_only", "This sandbox only accepts test cards, such as 4242 4242 4242 4242.", 422
            )
        if not re.fullmatch(r"\d{3}", req.cvc.get_secret_value()):
            raise GatewayError("invalid_cvc", "The security code should be 3 digits.", 422)
        now = self.clock()
        if (req.exp_year, req.exp_month) < (now.year, now.month):
            raise GatewayError("invalid_expiry", "That card's expiry date has passed.", 422)

        token = Token(
            id=_new_id("tok"),
            brand=card.brand,
            last4=number[-4:],
            exp_month=req.exp_month,
            exp_year=req.exp_year,
            expires_at=now + timedelta(minutes=self.token_minutes),
        )
        with connection(self.db_path) as conn, write_transaction(conn):
            conn.execute(
                "INSERT INTO tokens (id, brand, last4, exp_month, exp_year, outcome, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (token.id, token.brand, token.last4, token.exp_month, token.exp_year, card.outcome,
                 _ts(now), _ts(token.expires_at)),
            )  # fmt: skip
        return token

    # ------------------------------------------------------------------ charges

    def create_charge(self, req: ChargeRequest, idempotency_key: str | None) -> Charge:
        key = _require_key(idempotency_key)
        fingerprint = _fingerprint(req)
        with connection(self.db_path) as conn:
            with write_transaction(conn):
                existing = conn.execute("SELECT * FROM charges WHERE idempotency_key = ?", (key,)).fetchone()
                if existing is not None:
                    if existing["request_fingerprint"] != fingerprint:
                        raise GatewayError(
                            "idempotency_conflict", "This Idempotency-Key was used for a different charge.", 409
                        )
                    return self._load_charge(conn, existing["id"])  # a retry: the card is not charged again

                token = self._live_token(conn, req.card_token)
                forced = conn.execute("DELETE FROM next_charge RETURNING outcome, delay_seconds").fetchall()
                outcome = forced[0]["outcome"] if forced else token["outcome"]
                delay = self.slow_seconds
                if forced and forced[0]["delay_seconds"] is not None:
                    delay = forced[0]["delay_seconds"]

                if outcome == "succeed":
                    status, decline_code, receipt_id = "succeeded", None, _new_id("rcpt", 8)
                elif outcome == "slow":
                    status, decline_code, receipt_id = "processing", None, None
                else:
                    status, decline_code, receipt_id = "declined", outcome, None
                charge_id = _new_id("ch")
                now = _ts(self.clock())
                conn.execute(
                    "INSERT INTO charges (id, idempotency_key, request_fingerprint, token_id, amount_cents, currency, "
                    "description, reference, status, decline_code, receipt_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (charge_id, key, fingerprint, token["id"], req.amount_cents, req.currency, req.description,
                     req.reference, status, decline_code, receipt_id, now, now),
                )  # fmt: skip

            if status == "processing":
                # The processor is slow. A client with a short timeout gives up about here, yet the
                # charge still goes through: that is exactly the case clients must reconcile.
                self.sleep(delay)
                with write_transaction(conn):
                    conn.execute(
                        "UPDATE charges SET status = 'succeeded', receipt_id = ?, updated_at = ? WHERE id = ?",
                        (_new_id("rcpt", 8), _ts(self.clock()), charge_id),
                    )
            return self._load_charge(conn, charge_id)

    def get_charge(self, charge_id: str) -> Charge:
        with connection(self.db_path) as conn:
            return self._load_charge(conn, charge_id)

    def find_charge(self, idempotency_key: str) -> Charge:
        """The charge made with this key, if any: how a client finds out what happened after a timeout."""
        with connection(self.db_path) as conn:
            row = conn.execute("SELECT id FROM charges WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            if row is None:
                raise GatewayError("no_such_charge", "No charge was made with that idempotency key.", 404)
            return self._load_charge(conn, row["id"])

    # ------------------------------------------------------------------ refunds

    def create_refund(self, req: RefundRequest, idempotency_key: str | None) -> Refund:
        key = _require_key(idempotency_key)
        fingerprint = _fingerprint(req)
        with connection(self.db_path) as conn, write_transaction(conn):
            existing = conn.execute("SELECT * FROM refunds WHERE idempotency_key = ?", (key,)).fetchone()
            if existing is not None:
                if existing["request_fingerprint"] != fingerprint:
                    raise GatewayError(
                        "idempotency_conflict", "This Idempotency-Key was used for a different refund.", 409
                    )
                return _refund(existing)

            charge = conn.execute("SELECT * FROM charges WHERE id = ?", (req.charge_id,)).fetchone()
            if charge is None:
                raise GatewayError("no_such_charge", f"No charge {req.charge_id}.", 404)
            if charge["status"] != "succeeded":
                raise GatewayError("charge_not_refundable", f"A {charge['status']} charge can't be refunded.", 409)
            refundable = charge["amount_cents"] - charge["refunded_cents"]
            amount = req.amount_cents or refundable
            if amount <= 0 or amount > refundable:
                raise GatewayError(
                    "amount_too_large", "That is more than is left to refund.", 422, refundable_cents=refundable
                )

            now = _ts(self.clock())
            conn.execute(
                "UPDATE charges SET refunded_cents = refunded_cents + ?, updated_at = ? WHERE id = ?",
                (amount, now, charge["id"]),
            )
            refund_id = _new_id("re")
            conn.execute(
                "INSERT INTO refunds (id, idempotency_key, request_fingerprint, charge_id, amount_cents, status, "
                "receipt_id, reason, created_at) VALUES (?, ?, ?, ?, ?, 'succeeded', ?, ?, ?)",
                (refund_id, key, fingerprint, charge["id"], amount, _new_id("rcpt", 8), req.reason, now),
            )
            return _refund(conn.execute("SELECT * FROM refunds WHERE id = ?", (refund_id,)).fetchone())

    # ------------------------------------------------------------------ simulation

    def set_next_outcome(self, req: NextChargeOutcome) -> None:
        """Force the next charge's outcome, whatever card it uses. Consumed by that one charge."""
        with connection(self.db_path) as conn, write_transaction(conn):
            conn.execute(
                "INSERT OR REPLACE INTO next_charge (id, outcome, delay_seconds) VALUES (1, ?, ?)",
                (req.outcome, req.delay_seconds),
            )

    # ------------------------------------------------------------------ internals

    def _live_token(self, conn: sqlite3.Connection, token_id: str) -> sqlite3.Row:
        token = conn.execute("SELECT * FROM tokens WHERE id = ?", (token_id,)).fetchone()
        if token is None:
            raise GatewayError("invalid_token", "Unknown card token.", 404)
        if token["expires_at"] <= _ts(self.clock()):
            raise GatewayError("token_expired", "This card token has expired; capture the card again.", 409)
        return token

    @staticmethod
    def _load_charge(conn: sqlite3.Connection, charge_id: str) -> Charge:
        row = conn.execute(
            "SELECT c.*, t.brand AS card_brand, t.last4 AS card_last4 "
            "FROM charges c JOIN tokens t ON t.id = c.token_id WHERE c.id = ?",
            (charge_id,),
        ).fetchone()
        if row is None:
            raise GatewayError("no_such_charge", f"No charge {charge_id}.", 404)
        return Charge(
            id=row["id"],
            status=row["status"],
            amount_cents=row["amount_cents"],
            currency=row["currency"],
            card_brand=row["card_brand"],
            card_last4=row["card_last4"],
            decline_code=row["decline_code"],
            receipt_id=row["receipt_id"],
            refunded_cents=row["refunded_cents"],
            reference=row["reference"],
            description=row["description"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


def _refund(row: sqlite3.Row) -> Refund:
    return Refund(
        id=row["id"],
        charge_id=row["charge_id"],
        amount_cents=row["amount_cents"],
        status=row["status"],
        receipt_id=row["receipt_id"],
        reason=row["reason"],
        created_at=row["created_at"],
    )


def _require_key(idempotency_key: str | None) -> str:
    if not idempotency_key or not idempotency_key.strip():
        raise GatewayError(
            "idempotency_key_required", "Send an Idempotency-Key header, so a retry can't move money twice.", 400
        )
    return idempotency_key.strip()


def _fingerprint(model: BaseModel) -> str:
    return hashlib.sha256(model.model_dump_json().encode()).hexdigest()


def _new_id(prefix: str, length: int = 12) -> str:
    return f"{prefix}_" + "".join(secrets.choice(_ID_ALPHABET) for _ in range(length))


def _ts(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")
