"""Request and response schemas for the mock gateway. Money is integer cents."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, SecretStr

Outcome = Literal["succeed", "slow", "card_declined", "insufficient_funds", "expired_card", "incorrect_cvc"]


class TokenRequest(BaseModel):
    # SecretStr keeps the number and code out of logs, reprs and error messages.
    number: SecretStr = Field(description="Card number; spaces and dashes are ignored.")
    exp_month: int = Field(ge=1, le=12)
    exp_year: int = Field(ge=2000, le=2100)
    cvc: SecretStr


class Token(BaseModel):
    id: str
    brand: str
    last4: str
    exp_month: int
    exp_year: int
    expires_at: datetime


class ChargeRequest(BaseModel):
    amount_cents: int = Field(gt=0, le=1_000_000)
    currency: Literal["usd"] = "usd"
    card_token: str
    description: str | None = Field(default=None, max_length=200)
    reference: str | None = Field(
        default=None, max_length=64, description="Your reference, e.g. a confirmation number."
    )


class Charge(BaseModel):
    id: str
    status: Literal["processing", "succeeded", "declined"]
    amount_cents: int
    currency: str
    card_brand: str
    card_last4: str
    decline_code: str | None
    receipt_id: str | None
    refunded_cents: int
    reference: str | None
    description: str | None
    created_at: datetime
    updated_at: datetime


class RefundRequest(BaseModel):
    charge_id: str
    amount_cents: int | None = Field(default=None, gt=0, description="Defaults to everything not yet refunded.")
    reason: str | None = Field(default=None, max_length=200)


class Refund(BaseModel):
    id: str
    charge_id: str
    amount_cents: int
    status: Literal["succeeded"]
    receipt_id: str
    reason: str | None
    created_at: datetime


class NextChargeOutcome(BaseModel):
    outcome: Outcome
    delay_seconds: float | None = Field(default=None, ge=0, le=120, description="For 'slow': how late to answer.")
