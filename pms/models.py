"""Request and response schemas, shared by the service layer and the HTTP API.

Money is always integer cents. Dates are the property's local dates.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

ReservationStatus = Literal["held", "confirmed", "cancelled", "expired"]


class RoomType(BaseModel):
    code: str
    name: str
    beds: str
    max_occupancy: int
    description: str
    room_count: int
    min_rate_cents: int | None = Field(description="Lowest nightly rate over the bookable horizon.")
    max_rate_cents: int | None = Field(description="Highest nightly rate over the bookable horizon.")


class NightRate(BaseModel):
    night: date
    rate_cents: int


class RoomOption(BaseModel):
    room_type_code: str
    name: str
    beds: str
    max_occupancy: int
    fits_party: bool
    available_rooms: int = Field(description="Rooms of this type free on every night of the stay.")
    nightly_rates: list[NightRate]
    subtotal_cents: int
    tax_cents: int
    total_cents: int
    deposit_required_cents: int


class Availability(BaseModel):
    check_in: date
    check_out: date
    nights: int
    adults: int
    children: int
    free_cancellation_until: datetime
    options: list[RoomOption] = Field(description="Every room type, cheapest first.")


class Guest(BaseModel):
    first_name: str = Field(min_length=1, max_length=60)
    last_name: str = Field(min_length=1, max_length=60)
    phone: str | None = Field(default=None, max_length=30)
    email: str | None = Field(default=None, max_length=120)


class CreateReservationRequest(BaseModel):
    room_type_code: str
    check_in: date
    check_out: date
    adults: int = Field(ge=1, le=8)
    children: int = Field(default=0, ge=0, le=8)
    guest: Guest
    special_requests: str | None = Field(default=None, max_length=500)
    source: str = Field(default="api", max_length=30)


class ModifyReservationRequest(BaseModel):
    """Only the fields you send are changed."""

    check_in: date | None = None
    check_out: date | None = None
    room_type_code: str | None = None
    adults: int | None = Field(default=None, ge=1, le=8)
    children: int | None = Field(default=None, ge=0, le=8)
    guest_phone: str | None = Field(default=None, max_length=30)
    guest_email: str | None = Field(default=None, max_length=120)
    special_requests: str | None = Field(default=None, max_length=500)
    expected_version: int | None = Field(
        default=None,
        description="Reject the change if the reservation changed after this version was read.",
    )


class CancelReservationRequest(BaseModel):
    expected_version: int | None = None
    reason: str | None = Field(default=None, max_length=200)


class RecordPaymentRequest(BaseModel):
    kind: Literal["deposit", "refund"]
    status: Literal["succeeded", "declined", "failed"]
    amount_cents: int = Field(ge=0)
    gateway_reference: str = Field(
        min_length=1,
        max_length=80,
        description="Charge or refund id from the gateway. Recording the same one twice changes nothing.",
    )
    receipt_id: str | None = None
    decline_code: str | None = None
    card_brand: str | None = None
    card_last4: str | None = Field(default=None, pattern=r"^\d{4}$")


class Payment(BaseModel):
    kind: Literal["deposit", "refund"]
    status: Literal["succeeded", "declined", "failed"]
    amount_cents: int
    gateway_reference: str
    receipt_id: str | None
    decline_code: str | None
    card_brand: str | None
    card_last4: str | None
    created_at: datetime


class Reservation(BaseModel):
    confirmation_number: str
    status: ReservationStatus
    room_type_code: str
    room_type_name: str
    check_in: date
    check_out: date
    nights: int
    adults: int
    children: int
    guest: Guest
    special_requests: str | None
    nightly_rates: list[NightRate]
    subtotal_cents: int
    tax_cents: int
    total_cents: int
    deposit_due_cents: int
    deposit_paid_cents: int
    refunded_cents: int
    cancellation_fee_cents: int
    hold_expires_at: datetime | None = Field(description="Set while status is 'held' (waiting for a deposit).")
    free_cancellation_until: datetime
    version: int = Field(description="Increases on every change; send it back as expected_version.")
    created_at: datetime
    updated_at: datetime
    payments: list[Payment]


class ModificationResult(BaseModel):
    dry_run: bool
    previous_total_cents: int
    new_total_cents: int
    difference_cents: int
    reservation: Reservation = Field(description="The changed reservation, or what it would be for a dry run.")


class CancellationResult(BaseModel):
    dry_run: bool
    within_free_window: bool
    free_cancellation_until: datetime
    cancellation_fee_cents: int
    refund_due_cents: int = Field(description="Deposit money to refund through the gateway.")
    fee_outstanding_cents: int = Field(description="Part of the fee the deposit does not cover.")
    reservation: Reservation


class InventoryMismatch(BaseModel):
    room_type_code: str
    night: date
    total: int
    booked: int
    active_reservations: int


class ConsistencyReport(BaseModel):
    ok: bool
    nights_checked: int
    mismatches: list[InventoryMismatch]
