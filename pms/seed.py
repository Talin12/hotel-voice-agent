"""Build the PMS database for the demo: schema, room types, rooms, rates and inventory for the
booking horizon, the named reservations the demo script uses, and random background occupancy.

Run: python -m pms.seed [--db var/pms.db] [--start YYYY-MM-DD]
Every booking goes through the PMS service itself, so the seeded data obeys the same rules.
"""

from __future__ import annotations

import argparse
import os
import random
from datetime import date, datetime, time, timedelta
from pathlib import Path

from .db import connection, init_schema, write_transaction
from .errors import PMSError
from .models import CreateReservationRequest, Guest, RecordPaymentRequest, Reservation
from .service import PMS, utc_now
from .settings import HotelData, RoomTypeSpec, load_hotel

FRIDAY, SATURDAY = 4, 5
WEEKEND_NIGHTS = {FRIDAY, SATURDAY}
FIRST_NAMES = ["Olivia", "Liam", "Emma", "Noah", "Ava", "Mateo", "Sofia", "Ethan", "Mia", "Lucas", "Amara", "Hiro"]
LAST_NAMES = [
    "Nguyen",
    "Garcia",
    "Smith",
    "Kim",
    "Patel",
    "Johnson",
    "Brown",
    "Chen",
    "Rossi",
    "Murphy",
    "Cohen",
    "Silva",
]


def nightly_rate_cents(spec: RoomTypeSpec, night: date) -> int:
    dollars = spec.weekend_rate if night.weekday() in WEEKEND_NIGHTS else spec.weekday_rate
    return dollars * 100


def create_inventory(db_path: str | Path, hotel: HotelData, start: date) -> None:
    """A fresh database: room types, rooms, and rates and inventory for every night of the horizon."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)
    init_schema(db_path)
    nights = [start + timedelta(days=i) for i in range(hotel.rules.booking_horizon_days)]
    with connection(db_path) as conn, write_transaction(conn):
        for spec in hotel.room_types:
            conn.execute(
                "INSERT INTO room_types (code, name, beds, max_occupancy, description) VALUES (?, ?, ?, ?, ?)",
                (spec.code, spec.name, spec.beds, spec.max_occupancy, spec.description),
            )
            conn.executemany(
                "INSERT INTO rooms (number, room_type_code, floor) VALUES (?, ?, ?)",
                [(number, spec.code, int(number[0])) for number in spec.rooms],
            )
            conn.executemany(
                "INSERT INTO inventory (room_type_code, night, total, rate_cents) VALUES (?, ?, ?, ?)",
                [(spec.code, night.isoformat(), len(spec.rooms), nightly_rate_cents(spec, night)) for night in nights],
            )


def book(
    pms: PMS,
    room_type: str,
    check_in: date,
    nights: int,
    first_name: str,
    last_name: str,
    *,
    adults: int = 2,
    phone: str | None = None,
    confirmation_number: str | None = None,
) -> Reservation:
    """Book through the service. If a deposit is due, record a paid one so the hold doesn't lapse.
    (Seeded deposits have no matching charge in the payment gateway.)"""
    reservation = pms.create_reservation(
        CreateReservationRequest(
            room_type_code=room_type,
            check_in=check_in,
            check_out=check_in + timedelta(days=nights),
            adults=adults,
            guest=Guest(first_name=first_name, last_name=last_name, phone=phone),
            source="seed",
        ),
        confirmation_number=confirmation_number,
    )
    if reservation.status == "held":
        reference = f"seed-{reservation.confirmation_number}"
        reservation = pms.record_payment(
            reservation.confirmation_number,
            RecordPaymentRequest(
                kind="deposit",
                status="succeeded",
                amount_cents=reservation.deposit_due_cents,
                gateway_reference=reference,
                receipt_id=reference,
                card_brand="visa",
                card_last4="4242",
            ),
        )
    return reservation


def race_weekend(start: date) -> tuple[date, date]:
    """The Friday-to-Sunday stay where the seed leaves exactly one Juniper Suite (at least 3 days out)."""
    friday = _on_or_after(start + timedelta(days=3), FRIDAY)
    return friday, friday + timedelta(days=2)


def seed_demo_data(pms: PMS, hotel: HotelData, start: date, rng: random.Random) -> list[str]:
    """Named reservations for the demo script, then background bookings. Returns a summary."""
    friday, sunday = race_weekend(start)
    saturday = friday + timedelta(days=1)

    def day(n: int) -> date:
        return start + timedelta(days=n)

    # Fixtures go first so background bookings can't take their rooms.
    book(pms, "SUITE", friday, 2, "Grace", "Okafor", phone="+1 707 555 0110", confirmation_number="731500")
    book(pms, "KING", day(7), 2, "Maria", "Alvarez", phone="+1 707 555 0142", confirmation_number="482913")
    book(pms, "QUEEN", day(10), 2, "James", "Carter", phone="+1 415 555 0178", confirmation_number="517204")
    book(pms, "DOUBLE", day(1), 2, "Priya", "Shah", adults=3, phone="+1 650 555 0123", confirmation_number="639058")

    # Background bookings must leave exactly one Suite that weekend, and Garden Kings free
    # around the Alvarez stay so it can be moved or extended in the demo.
    protected = {("SUITE", friday), ("SUITE", saturday)} | {("KING", day(n)) for n in range(6, 11)}
    background = _fill_background(pms, hotel, start, rng, protected)
    background += _fill_to_capacity(pms, hotel, "QUEEN", saturday, rng)

    return [
        f"731500  Okafor   Juniper Suite    {_fmt(friday)} -> {_fmt(sunday)}  (one Suite left those nights: race demo)",
        f"482913  Alvarez  Garden King      {_fmt(day(7))} -> {_fmt(day(9))}  (modify demo)",
        f"517204  Carter   Courtyard Queen  {_fmt(day(10))} -> {_fmt(day(12))}  (cancel demo, free cancellation)",
        f"639058  Shah     Double Queen     {_fmt(day(1))} -> {_fmt(day(3))}  (inside 48 hours: agent hands off)",
        f"Courtyard Queen is sold out on {_fmt(saturday)}. Plus {background} background reservations.",
    ]


def availability_grid(pms: PMS, hotel: HotelData, start: date) -> list[str]:
    """Rooms still free per room type per night, as a printable grid."""
    with connection(pms.db_path) as conn:
        free = {
            (row["room_type_code"], row["night"]): row["free"]
            for row in conn.execute("SELECT room_type_code, night, total - booked AS free FROM inventory")
        }
    nights = [start + timedelta(days=i) for i in range(hotel.rules.booking_horizon_days)]
    lines = []
    for block in (nights[:15], nights[15:]):
        lines.append(" " * 8 + "".join(f"{night:%a}"[:2] + f"{night.day:>2} " for night in block))
        for spec in hotel.room_types:
            lines.append(f"{spec.code:<8}" + "".join(f"{free[(spec.code, n.isoformat())]:>4} " for n in block))
    return lines


def _fill_background(pms: PMS, hotel: HotelData, start: date, rng: random.Random, protected: set) -> int:
    """Random 1-3 night stays until each night reaches a target occupancy (busier at weekends),
    always leaving at least one room of each type free on the night a stay starts."""
    horizon_end = start + timedelta(days=hotel.rules.booking_horizon_days)
    created = 0
    for offset in range(hotel.rules.booking_horizon_days):
        night = start + timedelta(days=offset)
        occupancy = 0.7 if night.weekday() in WEEKEND_NIGHTS else 0.45
        for spec in hotel.room_types:
            if (spec.code, night) in protected:
                continue
            total = len(spec.rooms)
            target = min(total - 1, round(total * occupancy))
            for _ in range(total):
                if _booked(pms, spec.code, night) >= target:
                    break
                length = min(rng.choice([1, 1, 2, 2, 3]), (horizon_end - night).days)
                for i in range(1, length):  # stop the stay before any protected night
                    if (spec.code, night + timedelta(days=i)) in protected:
                        length = i
                        break
                try:
                    book(
                        pms,
                        spec.code,
                        night,
                        length,
                        rng.choice(FIRST_NAMES),
                        rng.choice(LAST_NAMES),
                        adults=min(spec.max_occupancy, rng.choice([1, 2, 2])),
                        phone=_phone(rng),
                    )
                    created += 1
                except PMSError:
                    break
    return created


def _fill_to_capacity(pms: PMS, hotel: HotelData, room_type: str, night: date, rng: random.Random) -> int:
    total = next(len(spec.rooms) for spec in hotel.room_types if spec.code == room_type)
    created = 0
    while _booked(pms, room_type, night) < total:
        book(pms, room_type, night, 1, rng.choice(FIRST_NAMES), rng.choice(LAST_NAMES), phone=_phone(rng))
        created += 1
    return created


def _booked(pms: PMS, room_type: str, night: date) -> int:
    with connection(pms.db_path) as conn:
        return conn.execute(
            "SELECT booked FROM inventory WHERE room_type_code = ? AND night = ?", (room_type, night.isoformat())
        ).fetchone()["booked"]


def _on_or_after(day: date, weekday: int) -> date:
    return day + timedelta(days=(weekday - day.weekday()) % 7)


def _fmt(day: date) -> str:
    return f"{day:%a %b} {day.day}"


def _phone(rng: random.Random) -> str:
    return f"+1 707 555 01{rng.randrange(100):02d}"  # 555-0100..0199 is reserved for fiction


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Create and seed the dummy PMS database.")
    parser.add_argument("--db", default=os.environ.get("PMS_DB_PATH", "var/pms.db"))
    parser.add_argument("--start", type=date.fromisoformat, help="First bookable night (default: today at the hotel)")
    parser.add_argument("--random-seed", type=int, default=7)
    args = parser.parse_args(argv)

    hotel = load_hotel()
    tz = hotel.rules.tz
    start = args.start or datetime.now(tz).date()
    clock = (lambda: datetime.combine(start, time(9), tzinfo=tz)) if args.start else utc_now

    create_inventory(args.db, hotel, start)
    pms = PMS(args.db, hotel, clock)
    summary = seed_demo_data(pms, hotel, start, random.Random(args.random_seed))
    report = pms.consistency_report()
    if not report.ok:
        raise SystemExit(f"Seed produced inconsistent inventory: {report.mismatches}")

    last = start + timedelta(days=hotel.rules.booking_horizon_days - 1)
    print(
        f"Seeded {args.db}: {hotel.name}, {sum(len(s.rooms) for s in hotel.room_types)} rooms, "
        f"nights {_fmt(start)} to {_fmt(last)} (today at the hotel is {_fmt(start)}).\n"
    )
    print("Demo reservations:")
    for line in summary:
        print("  " + line)
    print("\nRooms free per night:")
    for line in availability_grid(pms, hotel, start):
        print("  " + line)


if __name__ == "__main__":
    main()
