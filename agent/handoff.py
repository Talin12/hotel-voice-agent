"""Handing a caller to staff: a live transfer when the department is open, a callback ticket
when it is closed. The decision is made here from the configured opening hours, not by the
model, so it can't promise a transfer to an empty desk.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from .channel import Channel
from .config import PropertyConfig
from .prompt import describe_when
from .session import CallSession


class Handoff:
    def __init__(
        self,
        config: PropertyConfig,
        channel: Channel,
        tickets_path: Path | None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.config = config
        self.channel = channel
        self.tickets_path = tickets_path
        self.clock = clock

    @property
    def default_department(self) -> str:
        """The first configured department takes automatic hand-offs (fail-safe, unclear calls)."""
        return next(iter(self.config.handoff.departments))

    def hand_off(
        self, session: CallSession, department_key: str, reason: str, summary: str, callback_number: str | None
    ) -> dict:
        department = self.config.handoff.departments[department_key]
        local_now = self.clock().astimezone(self.config.property.tz)
        if department.is_open(local_now):
            session.log("handoff", mode="transfer", department=department_key, reason=reason, summary=summary)
            self.channel.transfer(department.label, department.transfer_number, summary)
            session.end(f"transferred to {department_key}")
            return {"status": "transferring", "to": department.label}

        ticket = self.create_ticket(session, department_key, reason, summary, callback_number)
        opening = department.next_opening(local_now)
        return {
            "status": "message_taken",
            "department": department.label,
            "ticket": ticket,
            "callback_number": callback_number or session.caller_number or "none given",
            "they_open": describe_when(opening, local_now) if opening else "unknown",
            "say": f"Tell the caller {department.label} is closed right now and will call them back after they open.",
        }

    def create_ticket(
        self, session: CallSession, department_key: str, reason: str, summary: str, callback_number: str | None
    ) -> str:
        """A follow-up for staff. In production this would go to the hotel's task system."""
        ticket = f"T-{secrets.token_hex(3).upper()}"
        entry = {
            "ticket": ticket,
            "created_at": self.clock().isoformat(timespec="seconds"),
            "call_id": session.call_id,
            "department": department_key,
            "reason": reason,
            "summary": summary,
            "callback_number": callback_number or session.caller_number,
        }
        if self.tickets_path:
            self.tickets_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.tickets_path, "a") as fh:
                fh.write(json.dumps(entry) + "\n")
        session.log("ticket_created", **entry)
        return ticket
