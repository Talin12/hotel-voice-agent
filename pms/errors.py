"""The one exception type the PMS raises for business-rule failures."""

from __future__ import annotations

from typing import Any


class PMSError(Exception):
    """A business-rule failure with a stable, machine-readable `code`.

    Clients (the agent's tool layer) branch on `code`, never on the message text. `details`
    carries what a client needs to recover, e.g. which nights were sold out.
    """

    def __init__(self, code: str, message: str, http_status: int = 400, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details
