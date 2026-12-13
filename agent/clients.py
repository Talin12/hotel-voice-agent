"""HTTP clients for the PMS and the payment gateway, as the agent platform sees them.

Every call has a timeout, and every failure becomes a ServiceError with a stable `code`, so the
tool layer can turn it into something the model can explain ("the booking system isn't
answering") instead of a stack trace. Only requests that are safe to repeat are retried: reads,
and writes carrying an idempotency key. A charge is never retried blindly; see deposits.py.
"""

from __future__ import annotations

from typing import Any

import httpx

from .config import ServiceSettings


class ServiceError(Exception):
    def __init__(self, service: str, code: str, message: str, http_status: int | None = None, details=None) -> None:
        super().__init__(f"{service}: {code}: {message}")
        self.service = service
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details or {}


class ServiceUnavailable(ServiceError):
    """Couldn't reach the service, or it failed with a 5xx. Nothing is known to have happened."""


class ServiceTimeout(ServiceUnavailable):
    """The request was sent but no answer came in time. It may or may not have taken effect."""


class _JSONService:
    def __init__(self, name: str, http: httpx.Client) -> None:
        self.name = name
        self.http = http

    def _request(self, method: str, path: str, *, retries: int = 0, timeout: float | None = None, **kwargs) -> Any:
        for attempt in range(retries + 1):
            try:
                return self._send(method, path, timeout=timeout, **kwargs)
            except ServiceUnavailable:
                if attempt == retries:
                    raise
        raise AssertionError("unreachable")

    def _send(self, method: str, path: str, *, timeout: float | None, **kwargs) -> Any:
        if timeout is not None:  # otherwise the client's own default applies
            kwargs["timeout"] = timeout
        try:
            response = self.http.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            raise ServiceTimeout(self.name, "timeout", f"no answer from {self.name} in time") from exc
        except httpx.TransportError as exc:
            raise ServiceUnavailable(self.name, "unavailable", f"can't reach {self.name}: {exc}") from exc
        if response.status_code >= 500:
            raise ServiceUnavailable(self.name, "unavailable", f"{self.name} failed with {response.status_code}")
        body = response.json() if response.content else {}
        if response.is_error:
            error = body.get("error", {}) if isinstance(body, dict) else {}
            raise ServiceError(
                self.name,
                error.get("code", "error"),
                error.get("message", response.text),
                response.status_code,
                error.get("details"),
            )
        return body


class PMSClient(_JSONService):
    def availability(self, check_in: str, check_out: str, adults: int, children: int, room_type: str | None) -> dict:
        params = {"check_in": check_in, "check_out": check_out, "adults": adults, "children": children}
        if room_type:
            params["room_type"] = room_type
        return self._request("GET", "/availability", params=params, retries=1)

    def create_reservation(self, body: dict, idempotency_key: str) -> dict:
        # Safe to retry: the same key returns the same reservation instead of booking again.
        return self._request(
            "POST", "/reservations", json=body, headers={"Idempotency-Key": idempotency_key}, retries=1
        )

    def get_reservation(self, confirmation_number: str) -> dict:
        return self._request("GET", f"/reservations/{confirmation_number}", retries=1)

    def find_reservations(self, last_name: str, phone: str | None) -> list[dict]:
        params = {"last_name": last_name} | ({"phone": phone} if phone else {})
        return self._request("GET", "/reservations", params=params, retries=1)

    def modify_reservation(self, confirmation_number: str, body: dict, dry_run: bool) -> dict:
        return self._request("PATCH", f"/reservations/{confirmation_number}", params={"dry_run": dry_run}, json=body)

    def cancel_reservation(self, confirmation_number: str, body: dict, dry_run: bool) -> dict:
        return self._request(
            "POST", f"/reservations/{confirmation_number}/cancel", params={"dry_run": dry_run}, json=body
        )

    def record_payment(self, confirmation_number: str, body: dict) -> dict:
        # Safe to retry: the PMS ignores a gateway reference it has already recorded.
        return self._request("POST", f"/reservations/{confirmation_number}/payments", json=body, retries=1)


class PaymentsClient(_JSONService):
    def tokenize(self, number: str, exp_month: int, exp_year: int, cvc: str) -> dict:
        body = {"number": number, "exp_month": exp_month, "exp_year": exp_year, "cvc": cvc}
        return self._request("POST", "/v1/tokens", json=body)

    def charge(self, amount_cents: int, card_token: str, reference: str, idempotency_key: str, timeout: float) -> dict:
        body = {"amount_cents": amount_cents, "card_token": card_token, "reference": reference}
        return self._request(
            "POST", "/v1/charges", json=body, headers={"Idempotency-Key": idempotency_key}, timeout=timeout
        )

    def find_charge(self, idempotency_key: str) -> dict | None:
        """The charge sent with this key, or None if the gateway never received it."""
        try:
            return self._request("GET", "/v1/charges", params={"idempotency_key": idempotency_key})
        except ServiceError as exc:
            if exc.code == "no_such_charge":
                return None
            raise

    def refund(self, charge_id: str, amount_cents: int, idempotency_key: str, reason: str) -> dict:
        body = {"charge_id": charge_id, "amount_cents": amount_cents, "reason": reason}
        return self._request("POST", "/v1/refunds", json=body, headers={"Idempotency-Key": idempotency_key}, retries=1)


def connect_services(settings: ServiceSettings) -> tuple[PMSClient, PaymentsClient]:
    pms = PMSClient("pms", httpx.Client(base_url=settings.pms_url, timeout=settings.timeout_seconds))
    payments = PaymentsClient(
        "payments", httpx.Client(base_url=settings.payments_url, timeout=settings.timeout_seconds)
    )
    return pms, payments
