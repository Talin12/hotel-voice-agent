"""Run the PMS (port 8001) and the payment gateway (port 8002) together. Ctrl-C stops both.

They are separate services with separate databases, as a hotel's PMS and its payment provider
would be; this script only saves you two terminals.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys

SERVICES = [
    ("PMS", "pms.app:app", 8001, {"PMS_DB_PATH": "var/pms.db"}),
    ("Payments", "payments.app:app", 8002, {"PAYMENTS_DB_PATH": "var/payments.db"}),
]


def main() -> None:
    if not os.path.exists("var/pms.db"):
        sys.exit("No PMS database yet: run `make seed` first.")
    # Treat `kill` like Ctrl-C, so the servers below are stopped too instead of being orphaned.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    processes = []
    for name, target, port, env in SERVICES:
        command = [sys.executable, "-m", "uvicorn", target, "--port", str(port), "--log-level", "warning"]
        processes.append(subprocess.Popen(command, env={**os.environ, **env}))
        print(f"{name:<9} http://localhost:{port}/docs")
    print("Ctrl-C to stop.")
    try:
        for process in processes:
            process.wait()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            process.wait(timeout=10)


if __name__ == "__main__":
    main()
