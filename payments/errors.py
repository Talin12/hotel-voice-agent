"""The one exception type the gateway raises. Clients branch on `code`."""

from __future__ import annotations

from typing import Any


class GatewayError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 400, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details
