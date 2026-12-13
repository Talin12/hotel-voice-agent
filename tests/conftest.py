from __future__ import annotations

from datetime import datetime, time

import pytest

from pms.seed import create_inventory
from pms.service import PMS
from pms.settings import load_hotel
from tests.helpers import TODAY, FakeClock


@pytest.fixture
def hotel():
    return load_hotel()


@pytest.fixture
def clock(hotel):
    return FakeClock(datetime.combine(TODAY, time(10), tzinfo=hotel.rules.tz))


@pytest.fixture
def pms(tmp_path, hotel, clock):
    """A PMS on a fresh database with 30 nights of inventory and no bookings.

    After every test, the inventory counters are recounted from the reservations themselves:
    whatever a test did, `booked` must equal the active reservations on every night."""
    db_path = tmp_path / "pms.db"
    create_inventory(db_path, hotel, TODAY)
    service = PMS(db_path, hotel, clock)
    yield service
    report = service.consistency_report()
    assert report.ok, report.mismatches
