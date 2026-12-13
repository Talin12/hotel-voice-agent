"""HTTP API for the dummy PMS. Deliberately thin: validate input, call the service, map errors.

Run: uvicorn pms.app:app --port 8001   (interactive docs at http://localhost:8001/docs)
"""

from __future__ import annotations

import os
from datetime import date

from fastapi import FastAPI, Header, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .errors import PMSError
from .models import (
    Availability,
    CancellationResult,
    CancelReservationRequest,
    ConsistencyReport,
    CreateReservationRequest,
    ModificationResult,
    ModifyReservationRequest,
    RecordPaymentRequest,
    Reservation,
    RoomType,
)
from .service import PMS
from .settings import load_hotel

DESCRIPTION = """
A small property management system for one hotel. It sells **room types** (not room numbers)
per night, keeps reservations, and records payment results posted by the agent platform.

* Money is integer **cents**; dates are the hotel's local dates (`YYYY-MM-DD`).
* Errors always look like `{"error": {"code": "sold_out", "message": "...", "details": {...}}}`.
  Branch on `code`.
* `POST /reservations` accepts an `Idempotency-Key` header: a retry with the same key and body
  returns the original reservation instead of booking twice.
* Changes and cancellations accept `?dry_run=true` for a quote, and `expected_version` for
  optimistic locking.
"""


def create_app(pms: PMS | None = None) -> FastAPI:
    if pms is None:
        pms = PMS(db_path=os.environ.get("PMS_DB_PATH", "var/pms.db"), hotel=load_hotel())

    app = FastAPI(title=f"{pms.hotel.name} PMS (dummy)", version="1.0.0", description=DESCRIPTION)
    app.state.pms = pms

    @app.middleware("http")
    async def tag_worker(request: Request, call_next):
        # Which server process answered: the race demo uses it to show several processes competing.
        response = await call_next(request)
        response.headers["X-PMS-Worker"] = str(os.getpid())
        return response

    @app.exception_handler(PMSError)
    async def pms_error(_: Request, exc: PMSError) -> JSONResponse:
        body = {"error": {"code": exc.code, "message": exc.message, "details": exc.details}}
        return JSONResponse(status_code=exc.http_status, content=jsonable_encoder(body))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        body = {
            "error": {
                "code": "invalid_request",
                "message": "Missing or invalid fields.",
                "details": {"errors": exc.errors()},
            }
        }
        return JSONResponse(status_code=422, content=jsonable_encoder(body))

    @app.get("/health", tags=["meta"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/room-types", response_model=list[RoomType], tags=["inventory"])
    def room_types() -> list[RoomType]:
        """Every room type with its occupancy and the range of nightly rates on sale."""
        return pms.list_room_types()

    @app.get("/availability", response_model=Availability, tags=["inventory"])
    def availability(
        check_in: date,
        check_out: date,
        adults: int = Query(1, ge=1, le=8),
        children: int = Query(0, ge=0, le=8),
        room_type: str | None = Query(None, description="Limit to one room type code."),
    ) -> Availability:
        """Rooms free on every night of the stay, with nightly rates, tax, total and any deposit."""
        return pms.check_availability(check_in, check_out, adults, children, room_type)

    @app.post("/reservations", response_model=Reservation, status_code=201, tags=["reservations"])
    def create_reservation(
        body: CreateReservationRequest,
        idempotency_key: str | None = Header(None, max_length=100, description="Makes retries safe."),
    ) -> Reservation:
        """Book a room type. Status is `confirmed`, or `held` (room kept for a few minutes) when a
        deposit is required. A full night returns 409 `sold_out` with the unavailable nights."""
        return pms.create_reservation(body, idempotency_key=idempotency_key)

    @app.get("/reservations", response_model=list[Reservation], tags=["reservations"])
    def find_reservations(last_name: str = Query(min_length=1), phone: str | None = None) -> list[Reservation]:
        """Upcoming reservations by guest last name, optionally narrowed by phone number."""
        return pms.find_reservations(last_name, phone)

    @app.get("/reservations/{confirmation_number}", response_model=Reservation, tags=["reservations"])
    def get_reservation(confirmation_number: str) -> Reservation:
        return pms.get_reservation(confirmation_number)

    @app.patch("/reservations/{confirmation_number}", response_model=ModificationResult, tags=["reservations"])
    def modify_reservation(
        confirmation_number: str, body: ModifyReservationRequest, dry_run: bool = False
    ) -> ModificationResult:
        """Change dates, room type, guests or contact details. All or nothing: if the new nights
        aren't free, the original reservation is untouched."""
        return pms.modify_reservation(confirmation_number, body, dry_run=dry_run)

    @app.post("/reservations/{confirmation_number}/cancel", response_model=CancellationResult, tags=["reservations"])
    def cancel_reservation(
        confirmation_number: str, body: CancelReservationRequest | None = None, dry_run: bool = False
    ) -> CancellationResult:
        """Cancel and release the nights. Returns the policy fee and the deposit refund due."""
        return pms.cancel_reservation(confirmation_number, body or CancelReservationRequest(), dry_run=dry_run)

    @app.post("/reservations/{confirmation_number}/payments", response_model=Reservation, tags=["payments"])
    def record_payment(confirmation_number: str, body: RecordPaymentRequest) -> Reservation:
        """Record a deposit or refund result from the gateway (declines too). A deposit that covers
        what is due confirms a held reservation."""
        return pms.record_payment(confirmation_number, body)

    @app.get("/admin/consistency", response_model=ConsistencyReport, tags=["admin"])
    def consistency() -> ConsistencyReport:
        """Recount every night from the reservations and compare with the inventory counters."""
        return pms.consistency_report()

    return app


app = create_app()
