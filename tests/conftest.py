from __future__ import annotations

import threading
from datetime import datetime, time

import pytest

from payments.db import init_schema as init_payments_schema
from payments.service import Gateway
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


@pytest.fixture
def release_slow_charge():
    """Set this event to let a 'slow processor' charge finish."""
    return threading.Event()


@pytest.fixture
def gateway(tmp_path, clock, release_slow_charge):
    db_path = tmp_path / "payments.db"
    init_payments_schema(db_path)
    return Gateway(db_path, clock=clock, sleep=lambda _seconds: release_slow_charge.wait(timeout=5))


@pytest.fixture
def env(pms, gateway, clock, tmp_path):
    """Everything an agent tool call needs, on in-process services (see tests/agent_env.py)."""
    from tests.agent_env import build_env

    return build_env(pms, gateway, clock, tmp_path)
