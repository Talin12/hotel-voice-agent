"""What the agent remembers during one call, and the call's event log.

Guardrails live here rather than in the prompt: which reservations this caller has proven they
own, which change or cancellation quote they actually heard, how many cards were declined, how
many turns in a row were unclear. The model can't talk its way past state it doesn't control.
"""

from __future__ import annotations

import json
import secrets
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass
class CallSession:
    call_id: str
    caller_number: str | None
    started_at: datetime
    log_path: Path | None = None
    # confirmation number -> reservation version: what this caller may discuss or change
    verified: dict[str, int] = field(default_factory=dict)
    booked_here: set[str] = field(default_factory=set)  # bookings made during this call
    bookings_by_request: dict[str, list[str]] = field(default_factory=dict)  # request fingerprint -> bookings
    # confirmation number -> fingerprint of the change or cancellation quote the caller heard
    quotes: dict[str, str] = field(default_factory=dict)
    deposit_attempts: Counter = field(default_factory=Counter)
    failed_verifications: int = 0
    unclear_streak: int = 0
    silence_streak: int = 0
    ended: bool = False
    end_reason: str | None = None
    events: list[dict] = field(default_factory=list)
    listener: Callable[[dict], None] | None = None  # e.g. the web console, to show events as they happen

    @classmethod
    def start(cls, caller_number: str | None, log_dir: Path | None = None, now: datetime | None = None) -> CallSession:
        now = now or datetime.now(timezone.utc)
        call_id = f"call-{now:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        log_path = log_dir / f"{call_id}.jsonl" if log_dir else None
        if log_path:
            log_path.parent.mkdir(parents=True, exist_ok=True)
        session = cls(call_id=call_id, caller_number=caller_number, started_at=now, log_path=log_path)
        session.log("call_started", caller_number=caller_number)
        return session

    def end(self, reason: str) -> None:
        if not self.ended:
            self.ended, self.end_reason = True, reason
            self.log("call_ended", reason=reason)

    def log(self, event: str, **data: Any) -> None:
        entry = {"at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "event": event, **data}
        self.events.append(entry)
        if self.log_path:
            with open(self.log_path, "a") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
        if self.listener:
            self.listener(entry)

    def tool_calls(self, name: str | None = None) -> list[dict]:
        return [e for e in self.events if e["event"] == "tool_call" and (name is None or e["tool"] == name)]
