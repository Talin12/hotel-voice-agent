"""PMS domain logic: availability, reservations, holds, payments and the inventory invariant.

How double-booking is prevented (read this part first):

1. Inventory is sold per room type per night. Each `inventory` row has `total` and `booked`,
   and a CHECK constraint makes the database itself refuse `booked > total`.
2. A booking claims every night of the stay with ONE conditional UPDATE,

       UPDATE inventory SET booked = booked + 1
       WHERE room_type_code = ? AND night >= ? AND night < ? AND booked < total

   and succeeds only if it changed one row per night. The WHERE clause *is* the availability
   check, evaluated atomically with the increment, so there is no earlier "is it free?" read
   whose answer could go stale. If any night is full, the transaction rolls back and no night
   of the stay is taken.
3. Every write runs inside BEGIN IMMEDIATE (db.write_transaction), so concurrent writers,
   threads or separate processes, queue for SQLite's write lock instead of interleaving.

Two callers racing for the last room therefore get exactly one booking and one `sold_out`.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import policy
from .db import connection, write_transaction
from .errors import PMSError
from .models import (
    Availability,
    CancellationResult,
    CancelReservationRequest,
    ConsistencyReport,
    CreateReservationRequest,
    Guest,
    InventoryMismatch,
    ModificationResult,
    ModifyReservationRequest,
    NightRate,
    Payment,
    RecordPaymentRequest,
    Reservation,
    RoomOption,
    RoomType,
)
from .settings import HotelData

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ts(moment: datetime) -> str:
    """Timestamps are stored as UTC ISO strings, so comparing the text compares the times."""
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _digits(phone: str | None) -> str:
    return re.sub(r"\D", "", phone or "")


class _SoldOut(Exception):
    """Internal signal that a claim failed. Raised inside the transaction so it rolls back."""

    def __init__(self, unavailable_nights: list[str]) -> None:
        super().__init__(unavailable_nights)
        self.unavailable_nights = unavailable_nights


class PMS:
    def __init__(self, db_path: str | Path, hotel: HotelData, clock: Clock = utc_now) -> None:
        self.db_path = db_path
        self.hotel = hotel
        self.rules = hotel.rules
        self.clock = clock  # injectable, so tests can move time to expire holds or cross deadlines

    # ------------------------------------------------------------------ reads

    def list_room_types(self) -> list[RoomType]:
        today = self._today().isoformat()
        with connection(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT rt.code, rt.name, rt.beds, rt.max_occupancy, rt.description,
                       (SELECT COUNT(*) FROM rooms r WHERE r.room_type_code = rt.code) AS room_count,
                       (SELECT MIN(rate_cents) FROM inventory i
                         WHERE i.room_type_code = rt.code AND i.night >= :today) AS min_rate_cents,
                       (SELECT MAX(rate_cents) FROM inventory i
                         WHERE i.room_type_code = rt.code AND i.night >= :today) AS max_rate_cents
                FROM room_types rt
                ORDER BY min_rate_cents
                """,
                {"today": today},
            ).fetchall()
        return [RoomType(**dict(row)) for row in rows]

    def check_availability(
        self,
        check_in: date,
        check_out: date,
        adults: int,
        children: int = 0,
        room_type_code: str | None = None,
    ) -> Availability:
        with connection(self.db_path) as conn:
            self._expire_holds_if_any(conn)
            nights = self._validate_stay(conn, check_in, check_out)
            room_types = conn.execute("SELECT * FROM room_types").fetchall()
            if room_type_code is not None:
                room_types = [self._room_type(conn, room_type_code)]
            rows = conn.execute(
                "SELECT room_type_code, night, total - booked AS free, rate_cents FROM inventory "
                "WHERE night >= ? AND night < ? ORDER BY night",
                (check_in.isoformat(), check_out.isoformat()),
            ).fetchall()

        by_type: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for row in rows:
            by_type[row["room_type_code"]].append(row)

        options = []
        for room_type in room_types:
            per_night = by_type[room_type["code"]]
            rates = [row["rate_cents"] for row in per_night]
            subtotal = sum(rates)
            tax = policy.tax_cents(subtotal, self.rules)
            complete = len(per_night) == len(nights)
            options.append(
                RoomOption(
                    room_type_code=room_type["code"],
                    name=room_type["name"],
                    beds=room_type["beds"],
                    max_occupancy=room_type["max_occupancy"],
                    fits_party=adults + children <= room_type["max_occupancy"],
                    available_rooms=min(row["free"] for row in per_night) if complete else 0,
                    nightly_rates=[NightRate(night=row["night"], rate_cents=row["rate_cents"]) for row in per_night],
                    subtotal_cents=subtotal,
                    tax_cents=tax,
                    total_cents=subtotal + tax,
                    deposit_required_cents=policy.deposit_due_cents(self.rules, room_type["code"], rates)
                    if complete
                    else 0,
                )
            )
        options.sort(key=lambda option: option.total_cents)
        return Availability(
            check_in=check_in,
            check_out=check_out,
            nights=len(nights),
            adults=adults,
            children=children,
            free_cancellation_until=policy.free_cancellation_deadline(self.rules, check_in),
            options=options,
        )

    def get_reservation(self, confirmation_number: str) -> Reservation:
        with connection(self.db_path) as conn:
            self._expire_holds_if_any(conn)
            return self._load(conn, self._row(conn, confirmation_number)["id"])

    def find_reservations(self, last_name: str, phone: str | None = None) -> list[Reservation]:
        """Upcoming held/confirmed reservations by last name, optionally narrowed by phone number."""
        with connection(self.db_path) as conn:
            self._expire_holds_if_any(conn)
            rows = conn.execute(
                "SELECT id, guest_phone FROM reservations "
                "WHERE guest_last_name = ? AND status IN ('held', 'confirmed') AND check_out >= ? "
                "ORDER BY check_in",
                (last_name.strip(), self._today().isoformat()),
            ).fetchall()
            wanted = _digits(phone)[-10:] if phone else None
            return [
                self._load(conn, row["id"])
                for row in rows
                if wanted is None or _digits(row["guest_phone"])[-10:] == wanted
            ]

    def consistency_report(self) -> ConsistencyReport:
        """Recount every night from the reservations themselves and compare with the counters."""
        with connection(self.db_path) as conn:
            self._expire_holds_if_any(conn)
            rows = conn.execute(
                """
                SELECT i.room_type_code, i.night, i.total, i.booked, COUNT(r.id) AS active_reservations
                FROM inventory i
                LEFT JOIN reservation_nights rn ON rn.night = i.night
                LEFT JOIN reservations r ON r.id = rn.reservation_id
                     AND r.room_type_code = i.room_type_code
                     AND r.status IN ('held', 'confirmed')
                GROUP BY i.room_type_code, i.night
                """
            ).fetchall()
        mismatches = [
            InventoryMismatch(**dict(row))
            for row in rows
            if row["booked"] != row["active_reservations"] or row["booked"] > row["total"]
        ]
        return ConsistencyReport(ok=not mismatches, nights_checked=len(rows), mismatches=mismatches)

    # ------------------------------------------------------------------ writes

    def create_reservation(
        self,
        req: CreateReservationRequest,
        *,
        idempotency_key: str | None = None,
        confirmation_number: str | None = None,
    ) -> Reservation:
        """Book a room type for a stay. Needs a deposit? It starts as a 'held' reservation that
        keeps the room for `hold_minutes` while the deposit is taken; otherwise it is confirmed."""
        fingerprint = hashlib.sha256(req.model_dump_json().encode()).hexdigest()
        with connection(self.db_path) as conn:
            try:
                with write_transaction(conn):
                    self._expire_holds(conn)
                    if idempotency_key:
                        prior = conn.execute(
                            "SELECT id, request_fingerprint FROM reservations WHERE idempotency_key = ?",
                            (idempotency_key,),
                        ).fetchone()
                        if prior is not None:
                            if prior["request_fingerprint"] != fingerprint:
                                raise PMSError(
                                    "idempotency_conflict",
                                    "This Idempotency-Key was already used for a different booking.",
                                    409,
                                )
                            return self._load(conn, prior["id"])  # a retry: same answer, nothing booked twice

                    room_type = self._room_type(conn, req.room_type_code)
                    self._check_occupancy(room_type, req.adults, req.children)
                    nights = self._validate_stay(conn, req.check_in, req.check_out)
                    rates = self._claim(conn, req.room_type_code, nights)

                    subtotal = sum(rates)
                    tax = policy.tax_cents(subtotal, self.rules)
                    deposit = policy.deposit_due_cents(self.rules, req.room_type_code, rates)
                    now = self.clock()
                    hold_expires_at = _ts(now + timedelta(minutes=self.rules.hold_minutes)) if deposit else None
                    cursor = conn.execute(
                        """
                        INSERT INTO reservations (
                            confirmation_number, status, room_type_code, check_in, check_out,
                            adults, children, guest_first_name, guest_last_name, guest_phone,
                            guest_email, special_requests, subtotal_cents, tax_cents, total_cents,
                            deposit_due_cents, hold_expires_at, idempotency_key, request_fingerprint,
                            source, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            confirmation_number or self._new_confirmation_number(conn),
                            "held" if deposit else "confirmed",
                            req.room_type_code,
                            req.check_in.isoformat(),
                            req.check_out.isoformat(),
                            req.adults,
                            req.children,
                            req.guest.first_name.strip(),
                            req.guest.last_name.strip(),
                            req.guest.phone,
                            req.guest.email,
                            req.special_requests,
                            subtotal,
                            tax,
                            subtotal + tax,
                            deposit,
                            hold_expires_at,
                            idempotency_key,
                            fingerprint,
                            req.source,
                            _ts(now),
                            _ts(now),
                        ),
                    )
                    self._write_nights(conn, cursor.lastrowid, nights, rates)
                    return self._load(conn, cursor.lastrowid)
            except _SoldOut as sold_out:
                raise self._sold_out_error(req.room_type_code, sold_out) from None

    def modify_reservation(
        self, confirmation_number: str, req: ModifyReservationRequest, *, dry_run: bool = False
    ) -> ModificationResult:
        """Change dates, room type, party size or contact details as one atomic step.

        dry_run=True runs the identical logic and rolls back: a quote that can't disagree
        with the real change. If the new nights aren't available, nothing changes.
        """
        with connection(self.db_path) as conn:
            try:
                with write_transaction(conn, commit=not dry_run):
                    self._expire_holds(conn)
                    row = self._row(conn, confirmation_number)
                    self._check_version(row, req.expected_version)
                    if row["status"] != "confirmed":
                        raise PMSError(
                            "not_modifiable",
                            f"A {row['status']} reservation can't be changed.",
                            409,
                            reservation_status=row["status"],
                        )
                    old_check_in = date.fromisoformat(row["check_in"])
                    old_check_out = date.fromisoformat(row["check_out"])
                    if self._today() >= old_check_in:
                        raise PMSError(
                            "not_modifiable", "The stay has started; the front desk handles changes now.", 409
                        )

                    check_in = req.check_in or old_check_in
                    check_out = req.check_out or old_check_out
                    room_type_code = req.room_type_code or row["room_type_code"]
                    adults = req.adults if req.adults is not None else row["adults"]
                    children = req.children if req.children is not None else row["children"]
                    self._check_occupancy(self._room_type(conn, room_type_code), adults, children)
                    now = _ts(self.clock())

                    if (check_in, check_out, room_type_code) != (old_check_in, old_check_out, row["room_type_code"]):
                        nights = self._validate_stay(conn, check_in, check_out)
                        # Release first, so the guest's own nights count as free for the new dates:
                        # moving or extending a stay in the last room must still work.
                        self._release(conn, row["room_type_code"], policy.stay_nights(old_check_in, old_check_out))
                        rates = self._claim(conn, room_type_code, nights)
                        subtotal = sum(rates)
                        tax = policy.tax_cents(subtotal, self.rules)
                        conn.execute("DELETE FROM reservation_nights WHERE reservation_id = ?", (row["id"],))
                        self._write_nights(conn, row["id"], nights, rates)
                        conn.execute(
                            "UPDATE reservations SET room_type_code = ?, check_in = ?, check_out = ?, "
                            "subtotal_cents = ?, tax_cents = ?, total_cents = ? WHERE id = ?",
                            (
                                room_type_code,
                                check_in.isoformat(),
                                check_out.isoformat(),
                                subtotal,
                                tax,
                                subtotal + tax,
                                row["id"],
                            ),
                        )

                    conn.execute(
                        """
                        UPDATE reservations
                        SET adults = ?, children = ?,
                            guest_phone = COALESCE(?, guest_phone),
                            guest_email = COALESCE(?, guest_email),
                            special_requests = COALESCE(?, special_requests),
                            version = version + 1, updated_at = ?
                        WHERE id = ?
                        """,
                        (adults, children, req.guest_phone, req.guest_email, req.special_requests, now, row["id"]),
                    )
                    updated = self._load(conn, row["id"])
                    result = ModificationResult(
                        dry_run=dry_run,
                        previous_total_cents=row["total_cents"],
                        new_total_cents=updated.total_cents,
                        difference_cents=updated.total_cents - row["total_cents"],
                        reservation=updated,
                    )
                return result
            except _SoldOut as sold_out:
                raise self._sold_out_error(room_type_code, sold_out) from None

    def cancel_reservation(
        self, confirmation_number: str, req: CancelReservationRequest, *, dry_run: bool = False
    ) -> CancellationResult:
        """Cancel and release the nights. Returns the fee and the deposit refund the policy allows;
        the caller refunds through the gateway and records the refund with record_payment."""
        with connection(self.db_path) as conn:
            with write_transaction(conn, commit=not dry_run):
                self._expire_holds(conn)
                row = self._row(conn, confirmation_number)
                self._check_version(row, req.expected_version)
                if row["status"] not in ("held", "confirmed"):
                    raise PMSError(
                        "not_cancellable",
                        f"This reservation is already {row['status']}.",
                        409,
                        reservation_status=row["status"],
                    )
                check_in = date.fromisoformat(row["check_in"])
                if self._today() > check_in:
                    raise PMSError(
                        "not_cancellable", "The arrival date has passed; the front desk handles no-shows.", 409
                    )

                first_night = conn.execute(
                    "SELECT rate_cents FROM reservation_nights WHERE reservation_id = ? ORDER BY night LIMIT 1",
                    (row["id"],),
                ).fetchone()["rate_cents"]
                terms = policy.cancellation_terms(
                    self.rules,
                    now=self.clock(),
                    check_in=check_in,
                    status=row["status"],
                    first_night_total_cents=first_night + policy.tax_cents(first_night, self.rules),
                    deposit_net_cents=row["deposit_paid_cents"] - row["refunded_cents"],
                )
                self._release(
                    conn, row["room_type_code"], policy.stay_nights(check_in, date.fromisoformat(row["check_out"]))
                )
                now = _ts(self.clock())
                conn.execute(
                    "UPDATE reservations SET status = 'cancelled', cancellation_fee_cents = ?, hold_expires_at = NULL, "
                    "cancelled_at = ?, version = version + 1, updated_at = ? WHERE id = ?",
                    (terms.fee_cents, now, now, row["id"]),
                )
                result = CancellationResult(
                    dry_run=dry_run,
                    within_free_window=terms.within_free_window,
                    free_cancellation_until=terms.free_until,
                    cancellation_fee_cents=terms.fee_cents,
                    refund_due_cents=terms.refund_cents,
                    fee_outstanding_cents=terms.fee_outstanding_cents,
                    reservation=self._load(conn, row["id"]),
                )
            return result

    def record_payment(self, confirmation_number: str, req: RecordPaymentRequest) -> Reservation:
        """Record a gateway result against a reservation. Idempotent on gateway_reference.

        Every attempt is kept, declines included. A successful deposit that covers what is due
        confirms a held reservation. If money arrives for a reservation that can no longer take
        it (the hold lapsed and the room sold, or it was cancelled), the payment is still recorded
        and a 409 tells the caller to refund it.
        """
        problem: PMSError | None = None
        with connection(self.db_path) as conn:
            with write_transaction(conn):
                self._expire_holds(conn)
                row = self._row(conn, confirmation_number)
                prior = conn.execute(
                    "SELECT reservation_id FROM payments WHERE gateway_reference = ?", (req.gateway_reference,)
                ).fetchone()
                if prior is not None:
                    if prior["reservation_id"] != row["id"]:
                        raise PMSError(
                            "payment_reference_conflict", "That gateway reference belongs to another reservation.", 409
                        )
                    return self._load(conn, row["id"])  # already recorded: a retry changes nothing

                is_success = req.status == "succeeded"
                if req.kind == "refund" and is_success:
                    refundable = row["deposit_paid_cents"] - row["refunded_cents"]
                    if req.amount_cents > refundable:
                        raise PMSError(
                            "refund_exceeds_deposit",
                            "Refunds can't exceed the deposit paid.",
                            422,
                            refundable_cents=refundable,
                        )

                now = _ts(self.clock())
                conn.execute(
                    "INSERT INTO payments (reservation_id, kind, status, amount_cents, gateway_reference, receipt_id, "
                    "decline_code, card_brand, card_last4, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        row["id"],
                        req.kind,
                        req.status,
                        req.amount_cents,
                        req.gateway_reference,
                        req.receipt_id,
                        req.decline_code,
                        req.card_brand,
                        req.card_last4,
                        now,
                    ),
                )
                if is_success and req.kind == "refund":
                    conn.execute(
                        "UPDATE reservations SET refunded_cents = refunded_cents + ?, version = version + 1, "
                        "updated_at = ? WHERE id = ?",
                        (req.amount_cents, now, row["id"]),
                    )
                elif is_success:
                    problem = self._apply_deposit(conn, row, req.amount_cents, now)
                reservation = self._load(conn, row["id"])
        if problem is not None:
            problem.details["reservation"] = reservation
            raise problem
        return reservation

    # ------------------------------------------------------------------ internals

    def _apply_deposit(self, conn: sqlite3.Connection, row: sqlite3.Row, amount: int, now: str) -> PMSError | None:
        paid = row["deposit_paid_cents"] + amount
        status = row["status"]
        conn.execute(
            "UPDATE reservations SET deposit_paid_cents = ?, version = version + 1, updated_at = ? WHERE id = ?",
            (paid, now, row["id"]),
        )
        if status == "cancelled":
            return PMSError(
                "reservation_cancelled",
                "Payment arrived for a cancelled reservation; refund it.",
                409,
                refund_due_cents=amount,
            )
        if status == "expired":
            # The caller paid after the hold lapsed: take the room back if it is still free.
            nights = policy.stay_nights(date.fromisoformat(row["check_in"]), date.fromisoformat(row["check_out"]))
            conn.execute("SAVEPOINT reclaim")
            try:
                self._claim(conn, row["room_type_code"], nights)
            except _SoldOut:
                conn.execute("ROLLBACK TO reclaim")
                conn.execute("RELEASE reclaim")
                return PMSError(
                    "hold_expired",
                    "The hold lapsed and the room was sold before the deposit arrived; refund it.",
                    409,
                    refund_due_cents=amount,
                )
            conn.execute("RELEASE reclaim")
            new_expiry = _ts(self.clock() + timedelta(minutes=self.rules.hold_minutes))
            conn.execute(
                "UPDATE reservations SET status = 'held', hold_expires_at = ? WHERE id = ?", (new_expiry, row["id"])
            )
            status = "held"
        if status == "held" and paid >= row["deposit_due_cents"]:
            conn.execute(
                "UPDATE reservations SET status = 'confirmed', hold_expires_at = NULL WHERE id = ?", (row["id"],)
            )
        return None

    def _claim(self, conn: sqlite3.Connection, room_type_code: str, nights: list[date]) -> list[int]:
        """Take one room of this type for every night, or raise _SoldOut. Returns the nightly rates."""
        first, end = nights[0].isoformat(), (nights[-1] + timedelta(days=1)).isoformat()
        claimed = {
            row["night"]: row["rate_cents"]
            for row in conn.execute(
                "UPDATE inventory SET booked = booked + 1 "
                "WHERE room_type_code = ? AND night >= ? AND night < ? AND booked < total "
                "RETURNING night, rate_cents",
                (room_type_code, first, end),
            ).fetchall()  # fetchall() runs the UPDATE to completion
        }
        if len(claimed) != len(nights):
            # The enclosing transaction rolls back the nights that *were* claimed.
            raise _SoldOut(sorted({night.isoformat() for night in nights} - claimed.keys()))
        return [claimed[night.isoformat()] for night in nights]

    def _release(self, conn: sqlite3.Connection, room_type_code: str, nights: list[date]) -> None:
        first, end = nights[0].isoformat(), (nights[-1] + timedelta(days=1)).isoformat()
        released = conn.execute(
            "UPDATE inventory SET booked = booked - 1 WHERE room_type_code = ? AND night >= ? AND night < ?",
            (room_type_code, first, end),
        ).rowcount
        if released != len(nights):
            raise RuntimeError(f"inventory rows missing for {room_type_code} {first}..{end}")

    def _expire_holds(self, conn: sqlite3.Connection) -> None:
        """Turn lapsed holds into 'expired' and give their nights back. Call inside a write transaction."""
        now = self.clock()
        lapsed = conn.execute(
            "SELECT id, room_type_code, check_in, check_out FROM reservations "
            "WHERE status = 'held' AND hold_expires_at <= ?",
            (_ts(now),),
        ).fetchall()
        for row in lapsed:
            self._release(
                conn,
                row["room_type_code"],
                policy.stay_nights(date.fromisoformat(row["check_in"]), date.fromisoformat(row["check_out"])),
            )
            conn.execute(
                "UPDATE reservations SET status = 'expired', version = version + 1, updated_at = ? WHERE id = ?",
                (_ts(now), row["id"]),
            )

    def _expire_holds_if_any(self, conn: sqlite3.Connection) -> None:
        """Lazy expiry before reads, so an unpaid hold never blocks a sale. It takes the write
        lock only when something has actually lapsed."""
        lapsed = conn.execute(
            "SELECT 1 FROM reservations WHERE status = 'held' AND hold_expires_at <= ? LIMIT 1",
            (_ts(self.clock()),),
        ).fetchone()
        if lapsed is not None:
            with write_transaction(conn):
                self._expire_holds(conn)

    def _validate_stay(self, conn: sqlite3.Connection, check_in: date, check_out: date) -> list[date]:
        today = self._today()
        if check_out <= check_in:
            raise PMSError("invalid_dates", "Check-out must be after check-in.", 422)
        if check_in < today:
            raise PMSError("invalid_dates", "Check-in is in the past.", 422, today=today)
        nights = policy.stay_nights(check_in, check_out)
        if len(nights) > self.rules.max_nights:
            raise PMSError(
                "stay_too_long",
                f"Stays are limited to {self.rules.max_nights} nights.",
                422,
                max_nights=self.rules.max_nights,
            )
        last_night = conn.execute("SELECT MAX(night) FROM inventory").fetchone()[0]
        last_check_out = date.fromisoformat(last_night) + timedelta(days=1) if last_night else today
        if check_out > last_check_out:
            raise PMSError(
                "outside_booking_window",
                f"Bookings must check out by {last_check_out.isoformat()}.",
                422,
                last_check_out=last_check_out,
            )
        return nights

    def _room_type(self, conn: sqlite3.Connection, code: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM room_types WHERE code = ?", (code,)).fetchone()
        if row is None:
            valid = [r["code"] for r in conn.execute("SELECT code FROM room_types ORDER BY code")]
            raise PMSError("unknown_room_type", f"There is no room type {code!r}.", 422, valid_room_types=valid)
        return row

    @staticmethod
    def _check_occupancy(room_type: sqlite3.Row, adults: int, children: int) -> None:
        if adults + children > room_type["max_occupancy"]:
            raise PMSError(
                "too_many_guests",
                f"The {room_type['name']} sleeps at most {room_type['max_occupancy']}.",
                422,
                max_occupancy=room_type["max_occupancy"],
            )

    @staticmethod
    def _check_version(row: sqlite3.Row, expected_version: int | None) -> None:
        if expected_version is not None and expected_version != row["version"]:
            raise PMSError(
                "version_conflict",
                "The reservation changed since you read it; read it again first.",
                409,
                current_version=row["version"],
            )

    @staticmethod
    def _row(conn: sqlite3.Connection, confirmation_number: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM reservations WHERE confirmation_number = ?", (confirmation_number.strip(),)
        ).fetchone()
        if row is None:
            raise PMSError("not_found", f"No reservation with confirmation number {confirmation_number}.", 404)
        return row

    @staticmethod
    def _sold_out_error(room_type_code: str, sold_out: _SoldOut) -> PMSError:
        return PMSError(
            "sold_out",
            f"No {room_type_code} room is free for every night of this stay.",
            409,
            room_type_code=room_type_code,
            unavailable_nights=sold_out.unavailable_nights,
        )

    @staticmethod
    def _write_nights(conn: sqlite3.Connection, reservation_id: int, nights: list[date], rates: list[int]) -> None:
        conn.executemany(
            "INSERT INTO reservation_nights (reservation_id, night, rate_cents) VALUES (?, ?, ?)",
            [(reservation_id, night.isoformat(), rate) for night, rate in zip(nights, rates, strict=True)],
        )

    @staticmethod
    def _new_confirmation_number(conn: sqlite3.Connection) -> str:
        """Six digits with no leading zero: easy to read back on a call and to key in."""
        while True:
            candidate = str(100_000 + secrets.randbelow(900_000))
            taken = conn.execute("SELECT 1 FROM reservations WHERE confirmation_number = ?", (candidate,)).fetchone()
            if taken is None:
                return candidate

    def _today(self) -> date:
        return self.clock().astimezone(self.rules.tz).date()

    def _load(self, conn: sqlite3.Connection, reservation_id: int) -> Reservation:
        row = conn.execute(
            "SELECT r.*, rt.name AS room_type_name FROM reservations r "
            "JOIN room_types rt ON rt.code = r.room_type_code WHERE r.id = ?",
            (reservation_id,),
        ).fetchone()
        nights = conn.execute(
            "SELECT night, rate_cents FROM reservation_nights WHERE reservation_id = ? ORDER BY night",
            (reservation_id,),
        ).fetchall()
        payments = conn.execute(
            "SELECT kind, status, amount_cents, gateway_reference, receipt_id, decline_code, card_brand, card_last4, "
            "created_at FROM payments WHERE reservation_id = ? ORDER BY id",
            (reservation_id,),
        ).fetchall()
        check_in = date.fromisoformat(row["check_in"])
        check_out = date.fromisoformat(row["check_out"])
        return Reservation(
            confirmation_number=row["confirmation_number"],
            status=row["status"],
            room_type_code=row["room_type_code"],
            room_type_name=row["room_type_name"],
            check_in=check_in,
            check_out=check_out,
            nights=(check_out - check_in).days,
            adults=row["adults"],
            children=row["children"],
            guest=Guest(
                first_name=row["guest_first_name"],
                last_name=row["guest_last_name"],
                phone=row["guest_phone"],
                email=row["guest_email"],
            ),
            special_requests=row["special_requests"],
            nightly_rates=[NightRate(night=n["night"], rate_cents=n["rate_cents"]) for n in nights],
            subtotal_cents=row["subtotal_cents"],
            tax_cents=row["tax_cents"],
            total_cents=row["total_cents"],
            deposit_due_cents=row["deposit_due_cents"],
            deposit_paid_cents=row["deposit_paid_cents"],
            refunded_cents=row["refunded_cents"],
            cancellation_fee_cents=row["cancellation_fee_cents"],
            hold_expires_at=row["hold_expires_at"],
            free_cancellation_until=policy.free_cancellation_deadline(self.rules, check_in),
            version=row["version"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            payments=[Payment(**dict(p)) for p in payments],
        )
