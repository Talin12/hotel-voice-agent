"""Small builders shared by the tests."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from pms.db import connection, write_transaction
from pms.models import CreateReservationRequest, Guest, RecordPaymentRequest
from pms.service import PMS

TODAY = date(2027, 1, 4)  # a Monday; inventory runs for 30 nights from here


class FakeClock:
    """A clock the test controls: call it for 'now', advance() to move time forward."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def day(offset: int) -> date:
    return TODAY + timedelta(days=offset)


def booking(
    room_type: str = "QUEEN", check_in: int = 7, nights: int = 2, last_name: str = "Doe", adults: int = 2, **extra
) -> CreateReservationRequest:
    return CreateReservationRequest(
        room_type_code=room_type,
        check_in=day(check_in),
        check_out=day(check_in + nights),
        adults=adults,
        guest=Guest(first_name="Sam", last_name=last_name, phone="+1 707 555 0199"),
        **extra,
    )


def payment(
    kind: str = "deposit", status: str = "succeeded", amount: int = 0, ref: str = "ch_1", **extra
) -> RecordPaymentRequest:
    return RecordPaymentRequest(kind=kind, status=status, amount_cents=amount, gateway_reference=ref, **extra)


def limit_rooms(pms: PMS, room_type: str, first: int, last: int, total: int) -> None:
    """Make only `total` rooms of a type sellable on nights day(first)..day(last), as if the
    rest were out of order. Only valid while nothing is booked on those nights."""
    with connection(pms.db_path) as conn, write_transaction(conn):
        conn.execute(
            "UPDATE inventory SET total = ? WHERE room_type_code = ? AND night BETWEEN ? AND ?",
            (total, room_type, day(first).isoformat(), day(last).isoformat()),
        )


def booked(pms: PMS, room_type: str, offset: int) -> int:
    with connection(pms.db_path) as conn:
        return conn.execute(
            "SELECT booked FROM inventory WHERE room_type_code = ? AND night = ?", (room_type, day(offset).isoformat())
        ).fetchone()["booked"]
