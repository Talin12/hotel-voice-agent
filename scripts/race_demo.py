"""Race demo: many callers try to book the last room at the same instant, over HTTP, against a
PMS running with several worker processes.

    python scripts/race_demo.py [--callers 20] [--workers 4]

It seeds a throwaway database, starts its own PMS server on a free port, fires every booking at
once, prints who won, then asks the PMS to recount inventory from the reservations.
Your demo database (var/pms.db) is not touched.
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import httpx

from pms.seed import race_weekend
from pms.settings import load_hotel


def main() -> None:
    parser = argparse.ArgumentParser(description="Many callers, one room, over HTTP.")
    parser.add_argument("--callers", type=int, default=20)
    parser.add_argument("--workers", type=int, default=4, help="PMS server processes")
    args = parser.parse_args()

    check_in, check_out = race_weekend(datetime.now(load_hotel().rules.tz).date())
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "race.db"
        subprocess.run([sys.executable, "-m", "pms.seed", "--db", str(db_path)], check=True, stdout=subprocess.DEVNULL)
        port = _free_port()
        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "pms.app:app",
                "--port",
                str(port),
                "--workers",
                str(args.workers),
                "--log-level",
                "warning",
            ],
            env={**os.environ, "PMS_DB_PATH": str(db_path)},
        )
        try:
            base_url = f"http://127.0.0.1:{port}"
            _wait_for_workers(base_url, args.workers)
            ok = race(base_url, args.callers, args.workers, check_in, check_out)
        finally:
            server.terminate()
            server.wait(timeout=10)
    sys.exit(0 if ok else 1)


def race(base_url: str, callers: int, workers: int, check_in: date, check_out: date) -> bool:
    stay = {"check_in": check_in.isoformat(), "check_out": check_out.isoformat(), "adults": 2, "room_type": "SUITE"}
    suite = httpx.get(f"{base_url}/availability", params=stay).json()["options"][0]
    print(
        f"{callers} callers try to book the {suite['name']} for {_fmt(check_in)} -> {_fmt(check_out)} "
        f"at the same instant."
    )
    print(
        f"Rooms of that type free for those nights: {suite['available_rooms']}. "
        f"PMS: {workers} worker processes sharing one SQLite file.\n"
    )

    barrier = threading.Barrier(callers)

    def attempt(caller: int) -> tuple[int, httpx.Response]:
        body = {
            **{k: stay[k] for k in ("check_in", "check_out", "adults")},
            "room_type_code": "SUITE",
            "guest": {"first_name": "Caller", "last_name": f"Number{caller:02d}"},
        }
        with httpx.Client(base_url=base_url, timeout=30) as client:
            client.get("/health")  # connect before the starting gun, so the bookings land together
            barrier.wait()
            return caller, client.post("/reservations", json=body)

    with ThreadPoolExecutor(callers) as pool:
        results = list(pool.map(attempt, range(1, callers + 1)))

    print("  caller  HTTP  result                                    PMS process")
    for caller, response in sorted(results, key=lambda item: (item[1].status_code != 201, item[0])):
        body = response.json()
        if response.status_code == 201:
            held = " (held for deposit)" if body["status"] == "held" else ""
            outcome = f"booked #{body['confirmation_number']}{held}"
        else:
            outcome = body["error"]["code"]
        print(f"  {caller:>6}  {response.status_code:>4}  {outcome:<40}  {response.headers.get('x-pms-worker', '?')}")

    booked = sum(response.status_code == 201 for _, response in results)
    sold_out = sum(
        response.status_code == 409 and response.json()["error"]["code"] == "sold_out" for _, response in results
    )
    processes = len({response.headers.get("x-pms-worker") for _, response in results})
    print(
        f"\n{booked} booking, {sold_out} sold_out, {callers - booked - sold_out} other outcomes; "
        f"served by {processes} different PMS processes."
    )

    report = httpx.get(f"{base_url}/admin/consistency").json()
    verdict = "matches" if report["ok"] else "DOES NOT match"
    print(f"Inventory recount: 'booked' {verdict} the reservations on all {report['nights_checked']} room-type nights.")
    return booked == 1 and report["ok"]


def _wait_for_workers(base_url: str, workers: int, timeout: float = 20.0) -> None:
    """Wait until the server answers, and give every worker process a moment to come up."""
    deadline = time.monotonic() + timeout
    seen: set[str] = set()
    while time.monotonic() < deadline and len(seen) < workers:
        try:
            response = httpx.get(f"{base_url}/health", timeout=1, headers={"Connection": "close"})
            seen.add(response.headers.get("x-pms-worker", ""))
        except httpx.TransportError:
            time.sleep(0.2)
    if not seen:
        raise SystemExit("The PMS server did not start.")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _fmt(day: date) -> str:
    return f"{day:%a %b} {day.day}"


if __name__ == "__main__":
    main()
