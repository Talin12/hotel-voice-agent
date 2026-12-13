"""The booking race: many callers, one room. Exactly one may win, whether the callers are
threads in one API process or separate processes sharing the database."""

from __future__ import annotations

import multiprocessing
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from pms.errors import PMSError
from pms.models import CancelReservationRequest, ModifyReservationRequest
from pms.service import PMS
from pms.settings import load_hotel
from tests.helpers import FakeClock, booked, booking, day, limit_rooms


def race(pms, requests):
    """Send every request at the same instant (a barrier releases all threads together).
    Returns each caller's confirmation number or error code."""
    barrier = threading.Barrier(len(requests))

    def attempt(request):
        barrier.wait()
        try:
            return pms.create_reservation(request).confirmation_number
        except PMSError as error:
            return error.code

    with ThreadPoolExecutor(len(requests)) as pool:
        return list(pool.map(attempt, requests))


def test_twenty_callers_race_for_the_last_suite(pms):
    limit_rooms(pms, "SUITE", 4, 5, total=1)
    outcomes = race(pms, [booking("SUITE", check_in=4, nights=2, last_name=f"Caller{i}") for i in range(20)])
    assert outcomes.count("sold_out") == 19
    assert booked(pms, "SUITE", 4) == booked(pms, "SUITE", 5) == 1


def test_overlapping_stays_cannot_share_the_last_room(pms):
    limit_rooms(pms, "KING", 5, 10, total=1)
    stays = [(7, 2), (8, 2), (8, 1), (6, 3), (5, 4)] * 4  # (check-in day, nights): every one includes night 8
    outcomes = race(
        pms, [booking("KING", check_in=s, nights=n, last_name=f"Caller{i}") for i, (s, n) in enumerate(stays)]
    )
    assert len([o for o in outcomes if o != "sold_out"]) == 1
    assert booked(pms, "KING", 8) == 1


def _book_in_another_process(db_path, now_iso, barrier, results, worker):
    pms = PMS(db_path, load_hotel(), FakeClock(datetime.fromisoformat(now_iso)))
    barrier.wait(timeout=60)
    try:
        request = booking("SUITE", check_in=4, nights=2, last_name=f"Process{worker}")
        results.put(pms.create_reservation(request).confirmation_number)
    except PMSError as error:
        results.put(error.code)


def test_separate_processes_race_for_the_last_suite(pms, clock):
    """Like several API worker processes on one database: SQLite's lock is on the file, not the process."""
    limit_rooms(pms, "SUITE", 4, 5, total=1)
    context = multiprocessing.get_context("spawn")
    workers = 6
    barrier, results = context.Barrier(workers), context.Queue()
    processes = [
        context.Process(
            target=_book_in_another_process, args=(str(pms.db_path), clock.now.isoformat(), barrier, results, i)
        )
        for i in range(workers)
    ]
    for process in processes:
        process.start()
    outcomes = [results.get(timeout=120) for _ in processes]
    for process in processes:
        process.join(timeout=60)
    assert outcomes.count("sold_out") == workers - 1


def test_random_concurrent_traffic_never_breaks_the_counts(pms):
    """Bookings, changes and cancellations from 8 threads on a tight inventory. The pms fixture
    then recounts every night from the reservations and compares with the counters."""
    limit_rooms(pms, "KING", 2, 12, total=2)

    def traffic(seed):
        rng = random.Random(seed)
        mine = []
        for _ in range(30):
            start = rng.randint(2, 10)
            try:
                roll = rng.random()
                if roll < 0.5 or not mine:
                    request = booking("KING", check_in=start, nights=rng.randint(1, 2), last_name=f"T{seed}")
                    mine.append(pms.create_reservation(request).confirmation_number)
                elif roll < 0.75:
                    pms.cancel_reservation(mine.pop(rng.randrange(len(mine))), CancelReservationRequest())
                else:
                    change = ModifyReservationRequest(check_in=day(start), check_out=day(start + rng.randint(1, 2)))
                    pms.modify_reservation(rng.choice(mine), change)
            except PMSError as error:
                assert error.code == "sold_out", error.code

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(traffic, range(8)))
    assert all(0 <= booked(pms, "KING", night) <= 2 for night in range(2, 13))
