"""HTTP API for the mock payment gateway.

Run: uvicorn payments.app:app --port 8002   (interactive docs at http://localhost:8002/docs)
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .cards import SANDBOX_CARDS
from .db import init_schema
from .errors import GatewayError
from .models import Charge, ChargeRequest, NextChargeOutcome, Refund, RefundRequest, Token, TokenRequest
from .service import Gateway

_CARD_TABLE = "\n".join(
    f"| `{n[:4]} {n[4:8]} {n[8:12]} {n[12:]}` | {card.brand} | {card.note} |" for n, card in SANDBOX_CARDS.items()
)

DESCRIPTION = f"""
A sandbox payment gateway for deposits and refunds. No real money; **only these test cards work**
(any future expiry, any 3-digit code):

| Card | Brand | Result |
|---|---|---|
{_CARD_TABLE}

* `POST /v1/charges` and `POST /v1/refunds` require an `Idempotency-Key` header. Repeating a request
  with the same key returns the original result and never moves money twice.
* A timeout is not a failure: look the charge up with `GET /v1/charges?idempotency_key=...`.
* `POST /v1/test/next-charge` forces the next charge's outcome, whatever the card.
"""


def create_app(gateway: Gateway | None = None) -> FastAPI:
    if gateway is None:
        gateway = Gateway(
            os.environ.get("PAYMENTS_DB_PATH", "var/payments.db"),
            slow_seconds=float(os.environ.get("PAYMENTS_SLOW_SECONDS", "6")),
        )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        init_schema(gateway.db_path)  # nothing to seed: the server creates its tables on startup
        yield

    app = FastAPI(title="Mock payment gateway", version="1.0.0", description=DESCRIPTION, lifespan=lifespan)
    app.state.gateway = gateway
    # The phone console's secure keypad posts card details here straight from the browser, so the
    # agent's own server only ever sees the token. Allow pages served from this machine.
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?",
        allow_methods=["POST"],
        allow_headers=["Content-Type"],
    )

    @app.exception_handler(GatewayError)
    async def gateway_error(_: Request, exc: GatewayError) -> JSONResponse:
        body = {"error": {"code": exc.code, "message": exc.message, "details": exc.details}}
        return JSONResponse(status_code=exc.http_status, content=jsonable_encoder(body))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Never echo the submitted values back: they may contain a card number.
        errors = [{"loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]
        body = {
            "error": {"code": "invalid_request", "message": "Missing or invalid fields.", "details": {"errors": errors}}
        }
        return JSONResponse(status_code=422, content=jsonable_encoder(body))

    @app.get("/health", tags=["meta"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/tokens", response_model=Token, status_code=201, tags=["cards"])
    def create_token(body: TokenRequest) -> Token:
        """Swap card details for a token (brand and last four digits only are kept)."""
        return gateway.create_token(body)

    @app.post("/v1/charges", response_model=Charge, status_code=201, tags=["charges"])
    def create_charge(body: ChargeRequest, idempotency_key: str | None = Header(None, max_length=100)) -> Charge:
        """Charge a token. The result's `status` is `succeeded`, `declined` (see `decline_code`) or,
        for a slow processor, `processing` until it completes."""
        return gateway.create_charge(body, idempotency_key)

    @app.get("/v1/charges", response_model=Charge, tags=["charges"])
    def find_charge(idempotency_key: str = Query(min_length=1)) -> Charge:
        """The charge made with this idempotency key. 404 means no charge was made: safe to retry."""
        return gateway.find_charge(idempotency_key)

    @app.get("/v1/charges/{charge_id}", response_model=Charge, tags=["charges"])
    def get_charge(charge_id: str) -> Charge:
        return gateway.get_charge(charge_id)

    @app.post("/v1/refunds", response_model=Refund, status_code=201, tags=["refunds"])
    def create_refund(body: RefundRequest, idempotency_key: str | None = Header(None, max_length=100)) -> Refund:
        """Refund all or part of a succeeded charge."""
        return gateway.create_refund(body, idempotency_key)

    @app.post("/v1/test/next-charge", status_code=204, tags=["simulation"])
    def force_next_outcome(body: NextChargeOutcome) -> Response:
        """Make the next charge decline, succeed or answer slowly, whatever card it uses."""
        gateway.set_next_outcome(body)
        return Response(status_code=204)

    return app


app = create_app()
