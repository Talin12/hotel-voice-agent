"""The tools the model can call, and the guards around them.

Each tool is a Pydantic input model (the same class gives the JSON schema the model sees and
validates what it sends), a description written for the model, and a handler. The handlers
enforce what must not depend on the model behaving:

* lookup_hotel_info returns only sections that exist: hotel facts come from the knowledge base.
* create_booking is idempotent within a call, so a repeated tool call can't book twice, and the AI
  can book only a few rooms per call (groups go to staff).
* collect_deposit charges only the exact amount the PMS says is due, for a booking made on this
  call (see deposits.py).
* find_reservation must succeed before a reservation can be changed or cancelled, and answers the
  same way whichever detail was wrong.
* change_reservation and cancel_reservation commit only what the caller was quoted first
  (confirm=false, then confirm=true with the same details).
* after the free-cancellation deadline, changes go to the front desk if the property says so.
* nothing is booked, charged, changed or cancelled on a turn the speech recognizer flagged as unclear.

Results are small dicts of phrases the model can say as they are: money is formatted, dates are
spelled out, and nothing needs calculating.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from .channel import Channel
from .clients import PaymentsClient, PMSClient, ServiceError, ServiceUnavailable
from .config import PropertyConfig
from .deposits import PaymentDesk, RefundFailed
from .formatting import day_label, guests_label, local_time, money, signed_money, spaced_digits
from .handoff import Handoff
from .kb import KnowledgeBase
from .session import CallSession

# ---------------------------------------------------------------------- inputs


class LookupInput(BaseModel):
    section_ids: list[str] = Field(min_length=1, max_length=4, description="One to four section ids from the list.")


class AvailabilityInput(BaseModel):
    check_in: date = Field(description="Arrival date, YYYY-MM-DD.")
    check_out: date = Field(description="Departure date, YYYY-MM-DD.")
    adults: int = Field(ge=1, le=8)
    children: int = Field(default=0, ge=0, le=8)
    room_type: str | None = Field(default=None, description="Only this room type code, if the caller asked for one.")


class BookingInput(BaseModel):
    room_type: str = Field(description="Room type code from check_availability, e.g. KING.")
    check_in: date
    check_out: date
    adults: int = Field(ge=1, le=8)
    children: int = Field(default=0, ge=0, le=8)
    first_name: str = Field(min_length=1, max_length=60)
    last_name: str = Field(min_length=1, max_length=60)
    phone: str | None = Field(default=None, description="Callback number. Leave empty to use the caller ID.")
    special_requests: str | None = Field(default=None, max_length=300, description="Requests to note, e.g. a crib.")
    another_room: bool = Field(
        default=False,
        description="True only for an additional room identical to one already booked on this call "
        "(same room type, dates, guests and name), when the caller wants more than one.",
    )


class DepositInput(BaseModel):
    confirmation_number: str
    amount: str = Field(description="The deposit amount you told the caller, e.g. $502.88.")


class FindInput(BaseModel):
    last_name: str = Field(min_length=1, max_length=60, description="Last name on the booking.")
    confirmation_number: str | None = Field(default=None, description="Digits only.")
    phone: str | None = Field(default=None, description="Phone number on the booking; empty uses the caller ID.")


class ChangeInput(BaseModel):
    confirmation_number: str
    confirm: bool = Field(description="false to quote the change to the caller; true to make it after they agree.")
    check_in: date | None = None
    check_out: date | None = None
    room_type: str | None = None
    adults: int | None = Field(default=None, ge=1, le=8)
    children: int | None = Field(default=None, ge=0, le=8)
    special_requests: str | None = Field(default=None, max_length=300)


class CancelInput(BaseModel):
    confirmation_number: str
    confirm: bool = Field(description="false to quote the fee and refund; true to cancel after the caller agrees.")
    reason: str | None = Field(default=None, max_length=200)


class HandoffInput(BaseModel):
    department: str
    reason: str = Field(max_length=200, description="Why, in a few words.")
    summary: str = Field(max_length=600, description="What staff need to know, so the caller needn't repeat it.")
    callback_number: str | None = Field(default=None, description="If a message is taken; empty uses the caller ID.")


class EndCallInput(BaseModel):
    reason: str = Field(default="caller_done", max_length=100)


# ---------------------------------------------------------------------- toolbox


CHANGED_MEANWHILE = "The booking changed a moment ago. Look it up again and quote again."


class ToolFailure(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_model: type[BaseModel]
    handler: Callable[[Any], dict]


class Toolbox:
    def __init__(
        self,
        *,
        config: PropertyConfig,
        kb: KnowledgeBase,
        pms: PMSClient,
        payments: PaymentsClient,
        channel: Channel,
        handoff: Handoff,
        session: CallSession,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        desk: PaymentDesk | None = None,
    ) -> None:
        self.config = config
        self.kb = kb
        self.pms = pms
        self.channel = channel
        self.handoff = handoff
        self.session = session
        self.clock = clock
        self.tz = config.property.tz
        self.desk = desk or PaymentDesk(
            config=config, pms=pms, payments=payments, channel=channel, handoff=handoff, session=session
        )
        self._tools = {tool.name: tool for tool in self._catalog()}

    def _catalog(self) -> list[Tool]:
        # The order is fixed: tools render first in the prompt, so a stable order keeps it cacheable.
        return [
            Tool("lookup_hotel_info",
                 "Get facts about the hotel: policies, amenities, hours, location, nearby places, FAQs. Call it "
                 "before answering any question about the hotel, with the ids of the sections that could answer "
                 "it. Answer only from what it returns.", LookupInput, self.lookup_hotel_info),
            Tool("check_availability",
                 "Rooms free for every night of a stay, with nightly rates, the total including tax, and any "
                 "deposit. Use it before offering rooms, and again if the dates or party change.",
                 AvailabilityInput, self.check_availability),
            Tool("create_booking",
                 "Book one room after the caller has heard the room, dates, guests and total and said yes. "
                 "Returns a confirmed booking, or one held while a deposit is taken.", BookingInput,
                 self.create_booking),
            Tool("collect_deposit",
                 "Take the deposit for a held booking from this call. Puts the caller on a secure keypad to "
                 "enter their card; you never hear it. Call only after the caller agreed to pay the amount.",
                 DepositInput, self.collect_deposit),
            Tool("find_reservation",
                 "Verify the caller and find their booking, by confirmation number plus last name, or by last "
                 "name plus the booking's phone number. Required before discussing or changing a booking.",
                 FindInput, self.find_reservation),
            Tool("change_reservation",
                 "Change a verified booking's dates, room type, guests or requests. First call with "
                 "confirm=false to get the new total and tell the caller; then confirm=true with the same "
                 "details once they agree.", ChangeInput, self.change_reservation),
            Tool("cancel_reservation",
                 "Cancel a verified booking, or a held booking whose deposit wasn't paid. First call with "
                 "confirm=false to get the fee and refund and tell the caller; then confirm=true once they agree.",
                 CancelInput, self.cancel_reservation),
            Tool("hand_off_to_staff",
                 "Transfer the call to a department if it is open, or take a message for a callback if it is "
                 "closed. Tell the caller what's happening first.", HandoffInput, self.hand_off_to_staff),
            Tool("end_call", "Hang up, after you have said goodbye.", EndCallInput, self.end_call),
        ]  # fmt: skip

    def definitions(self) -> list[dict]:
        definitions = []
        for tool in self._tools.values():
            schema = _schema(tool.input_model)
            if tool.name == "lookup_hotel_info":
                schema["properties"]["section_ids"]["items"]["enum"] = self.kb.ids
            if tool.name == "hand_off_to_staff":
                schema["properties"]["department"]["enum"] = list(self.config.handoff.departments)
            definitions.append({"name": tool.name, "description": tool.description, "input_schema": schema})
        return definitions

    def run(self, name: str, raw_input: dict) -> tuple[dict, bool]:
        """Run one tool call. Never raises: every failure becomes a result the model can act on."""
        started = time.monotonic()
        try:
            tool = self._tools.get(name)
            if tool is None:
                raise ToolFailure("unknown_tool", f"There is no tool called {name}.")
            result = tool.handler(tool.input_model.model_validate(raw_input))
        except ValidationError as exc:
            problems = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()]
            result = {"error": "invalid_input", "problems": problems}
        except ToolFailure as exc:
            result = {"error": exc.code, "message": exc.message}
        except ServiceUnavailable as exc:
            system = "booking" if exc.service == "pms" else "payment"
            result = {
                "error": "system_unavailable",
                "message": f"The {system} system isn't responding. Apologize, and offer to take a message or "
                "connect the caller with staff.",
            }
        except ServiceError as exc:
            result = {"error": exc.code, "message": exc.message} | ({"details": exc.details} if exc.details else {})
        except Exception:  # a bug in our own code must not take the call down
            self.session.log("tool_crashed", tool=name, traceback=traceback.format_exc())
            result = {"error": "internal_error", "message": "Something went wrong. Offer to connect the caller."}
        elapsed = round((time.monotonic() - started) * 1000)
        self.session.log("tool_call", tool=name, input=raw_input, result=result, ms=elapsed)
        self.channel.show(f"{name}({_brief(raw_input)}) -> {_brief(result)} [{elapsed} ms]")
        return result, "error" in result

    # ------------------------------------------------------------------ handlers

    def lookup_hotel_info(self, args: LookupInput) -> dict:
        unknown = [section_id for section_id in args.section_ids if section_id not in self.kb.ids]
        if unknown:
            raise ToolFailure("unknown_section", f"No sections {unknown}; use ids from the list in your instructions.")
        return {"sections": [{"id": s.id, "facts": s.text} for s in self.kb.lookup(args.section_ids)]}

    def check_availability(self, args: AvailabilityInput) -> dict:
        data = self.pms.availability(
            args.check_in.isoformat(), args.check_out.isoformat(), args.adults, args.children, args.room_type
        )
        return self._present_availability(data)

    def create_booking(self, args: BookingInput) -> dict:
        permissions = self.config.permissions
        if not permissions.can_book:
            raise ToolFailure("not_allowed", "Phone bookings aren't available here; hand off to staff.")
        self._require_clear_line()
        if len(self.session.booked_here) >= permissions.max_rooms_per_call:
            raise ToolFailure(
                "group_booking",
                f"More than {permissions.max_rooms_per_call} rooms on one call is a group booking. Explain that the "
                "reservations office handles groups, and hand off.",
            )
        body = {
            "room_type_code": args.room_type,
            "check_in": args.check_in.isoformat(),
            "check_out": args.check_out.isoformat(),
            "adults": args.adults,
            "children": args.children,
            "guest": {"first_name": args.first_name, "last_name": args.last_name,
                      "phone": args.phone or self.session.caller_number},
            "special_requests": args.special_requests,
            "source": "voice_agent",
        }  # fmt: skip
        # The same booking request on the same call gets the same key: a repeated tool call books once.
        # An extra identical room is asked for explicitly (another_room) and gets a key of its own.
        fingerprint = _fingerprint(body)
        earlier = self.session.bookings_by_request.setdefault(fingerprint, [])
        key = f"{self.session.call_id}:booking:{fingerprint}"
        if args.another_room and earlier:
            key += f":room-{len(earlier) + 1}"
        try:
            reservation = self.pms.create_reservation(body, key)
            if reservation["status"] in ("cancelled", "expired"):
                # This exact request booked a room earlier on the call that has since been cancelled or has
                # lapsed; its key would only return that old booking, so book afresh.
                key += f":after-{reservation['confirmation_number']}"
                reservation = self.pms.create_reservation(body, key)
        except ServiceError as exc:
            if exc.code != "sold_out":
                raise
            return {
                "error": "sold_out",
                "message": "Someone else booked the last of that room type for these dates a moment ago.",
                "unavailable_nights": [day_label(n) for n in exc.details.get("unavailable_nights", [])],
                **self._alternatives(args, exclude=args.room_type),
            }

        number = reservation["confirmation_number"]
        if number in self.session.booked_here:
            # The same request again: the PMS returned the booking already made, and nothing new was booked.
            repeat = {**self._summary(reservation), "status": "already_booked_on_this_call",
                      "booking_status": reservation["status"],
                      "message": "This exact booking was already made on this call, so nothing new was booked. If "
                      "the caller wants another identical room, call create_booking again with another_room "
                      "set to true."}  # fmt: skip
            if reservation["status"] == "held":
                repeat.pop("say_confirmation_number", None)
            return repeat
        self.session.booked_here.add(number)
        earlier.append(number)
        self.session.verified[number] = reservation["version"]
        summary = self._summary(reservation)
        if reservation["status"] == "held":
            summary.pop("say_confirmation_number")
            return {
                **summary,
                "status": "held_for_deposit",
                "deposit": money(reservation["deposit_due_cents"]),
                "deposit_is": "the first night plus tax, refundable until the free-cancellation deadline",
                "room_held_until": local_time(reservation["hold_expires_at"], self.tz),
                "next_step": "Tell the caller the deposit and ask whether to take it now on the secure keypad. Call "
                "collect_deposit only after they agree. Don't give the confirmation number until it is paid.",
            }
        return {**summary, "status": "confirmed", "payment": "nothing to pay now; the stay is paid at check-in"}

    def collect_deposit(self, args: DepositInput) -> dict:
        number = _digits(args.confirmation_number)
        if number not in self.session.booked_here:
            raise ToolFailure("not_allowed", "Deposits can only be taken for a booking made on this call.")
        self._require_clear_line()
        return self.desk.collect_deposit(number, args.amount)

    def find_reservation(self, args: FindInput) -> dict:
        limit = self.config.permissions.max_failed_verifications
        if self.session.failed_verifications >= limit:
            raise ToolFailure("too_many_attempts", "Too many unsuccessful lookups. Offer to connect the front desk.")
        match = None
        if args.confirmation_number:
            try:
                candidate = self.pms.get_reservation(_digits(args.confirmation_number))
            except ServiceError as exc:
                if exc.code != "not_found":
                    raise
                candidate = None
            if candidate and _same_name(candidate["guest"]["last_name"], args.last_name):
                match = candidate
        else:
            phone = args.phone or self.session.caller_number
            if not phone:
                raise ToolFailure("need_more_details", "Ask for the confirmation number or the booking's phone number.")
            found = self.pms.find_reservations(args.last_name, phone)
            if len(found) > 1:
                return {"found": False, "message": "More than one booking matches. Ask for the confirmation number."}
            match = found[0] if found else None

        if match is None:
            self.session.failed_verifications += 1
            return {
                "found": False,
                "message": "No booking matches those details. Don't say which detail didn't match; ask the caller "
                "to check them.",
                "attempts_left": limit - self.session.failed_verifications,
            }
        number = match["confirmation_number"]
        self.session.verified[number] = match["version"]
        return {
            "found": True,
            **self._summary(match),
            "deposit_paid": money(match["deposit_paid_cents"] - match["refunded_cents"]),
            "special_requests": match["special_requests"] or "none",
            "changes_by_phone": self._change_policy(match),
        }

    def change_reservation(self, args: ChangeInput) -> dict:
        number = self._verified(args.confirmation_number)
        reservation = self.pms.get_reservation(number)
        self._check_changeable(reservation)
        changes = {
            "check_in": args.check_in.isoformat() if args.check_in else None,
            "check_out": args.check_out.isoformat() if args.check_out else None,
            "room_type_code": args.room_type,
            "adults": args.adults,
            "children": args.children,
            "special_requests": args.special_requests,
        }
        changes = {field: value for field, value in changes.items() if value is not None}
        if not changes:
            raise ToolFailure("nothing_to_change", "Say what should change.")
        quote = f"change:{_fingerprint(changes)}"

        if not args.confirm:
            result = self.pms.modify_reservation(number, changes | {"expected_version": reservation["version"]}, True)
            self.session.quotes[number] = f"{quote}@{reservation['version']}"
            new = result["reservation"]
            return {
                "quote": True,
                "room": new["room_type_name"],
                "check_in": day_label(new["check_in"]),
                "check_out": day_label(new["check_out"]),
                "guests": guests_label(new["adults"], new["children"]),
                "new_total_with_tax": money(result["new_total_cents"]),
                "difference": signed_money(result["difference_cents"]),
                "next_step": "Tell the caller and ask them to confirm. Then call again with confirm=true and the same "
                "details.",
            }

        version = self._quoted_version(number, quote)
        try:
            result = self.pms.modify_reservation(number, changes | {"expected_version": version}, False)
        except ServiceError as exc:
            if exc.code == "version_conflict":
                self.session.quotes.pop(number, None)
                raise ToolFailure("changed_meanwhile", CHANGED_MEANWHILE) from None
            raise
        self.session.quotes.pop(number, None)
        self.session.verified[number] = result["reservation"]["version"]
        return {
            "changed": True,
            **self._summary(result["reservation"]),
            "difference": signed_money(result["difference_cents"]),
            "deposit": "any deposit already paid stays with the booking",
        }

    def cancel_reservation(self, args: CancelInput) -> dict:
        number = self._verified(args.confirmation_number)
        reservation = self.pms.get_reservation(number)
        if reservation["status"] != "held":  # releasing an unpaid hold costs nothing, so is always allowed
            self._check_changeable(reservation)
        quote = "cancel"
        body = {"reason": args.reason}

        if not args.confirm:
            result = self.pms.cancel_reservation(number, body | {"expected_version": reservation["version"]}, True)
            self.session.quotes[number] = f"{quote}@{reservation['version']}"
            refund = result["refund_due_cents"]
            return {
                "quote": True,
                "fee": money(result["cancellation_fee_cents"]),
                "refund": f"{money(refund)} back to the card used for the deposit" if refund else "nothing to refund",
                "next_step": "Tell the caller and ask them to confirm; then call again with confirm=true.",
            }

        version = self._quoted_version(number, quote)
        try:
            result = self.pms.cancel_reservation(number, body | {"expected_version": version}, False)
        except ServiceError as exc:
            if exc.code == "version_conflict":
                self.session.quotes.pop(number, None)
                raise ToolFailure("changed_meanwhile", CHANGED_MEANWHILE) from None
            raise
        self.session.quotes.pop(number, None)
        response = {"cancelled": True, "confirmation_number": number, "fee": money(result["cancellation_fee_cents"])}
        refund = result["refund_due_cents"]
        if refund > 0:
            try:
                cards = self.desk.refund_deposit(result["reservation"], refund, args.reason or "cancelled by guest")
                response["refund"] = f"{money(refund)} refunded to the {' and '.join(cards)}"
            except (RefundFailed, ServiceError) as exc:
                ticket = self.handoff.create_ticket(
                    self.session, "reservations_office" if "reservations_office" in self.config.handoff.departments
                    else self.handoff.default_department, "refund needs processing",
                    f"Booking {number} was cancelled and {money(refund)} is due back, but the automatic refund "
                    f"failed ({exc}).", None,
                )  # fmt: skip
                response["refund"] = f"{money(refund)} is due back; the reservations office will process it"
                response["ticket"] = ticket
        return response

    def hand_off_to_staff(self, args: HandoffInput) -> dict:
        if args.department not in self.config.handoff.departments:
            raise ToolFailure("unknown_department", f"Use one of {list(self.config.handoff.departments)}.")
        return self.handoff.hand_off(self.session, args.department, args.reason, args.summary, args.callback_number)

    def end_call(self, args: EndCallInput) -> dict:
        self.session.end(args.reason)
        return {"status": "call_ended"}

    # ------------------------------------------------------------------ helpers

    def _present_availability(self, data: dict) -> dict:
        options, unavailable = [], []
        for option in data["options"]:
            if not option["fits_party"]:
                unavailable.append(f"{option['name']}: sleeps only {option['max_occupancy']}")
            elif option["available_rooms"] < 1:
                unavailable.append(f"{option['name']}: sold out for these dates")
            else:
                deposit = option["deposit_required_cents"]
                options.append({
                    "room_type": option["room_type_code"],
                    "name": option["name"],
                    "beds": option["beds"],
                    "sleeps": option["max_occupancy"],
                    "rooms_left": option["available_rooms"],
                    "nightly_rates": _rates_phrase(option["nightly_rates"]),
                    "total_with_tax": money(option["total_cents"]),
                    "deposit": f"{money(deposit)} due when booking (first night plus tax)" if deposit
                    else "none, the stay is paid at check-in",
                })  # fmt: skip
        return {
            "check_in": day_label(data["check_in"]),
            "check_out": day_label(data["check_out"]),
            "nights": data["nights"],
            "guests": guests_label(data["adults"], data["children"]),
            "options": options,
            "unavailable": unavailable,
            "free_cancellation_until": local_time(data["free_cancellation_until"], self.tz),
        }

    def _alternatives(self, args: BookingInput, exclude: str) -> dict:
        try:
            data = self.pms.availability(
                args.check_in.isoformat(), args.check_out.isoformat(), args.adults, args.children, None
            )
        except ServiceError:
            return {"alternatives": []}
        options = [o for o in self._present_availability(data)["options"] if o["room_type"] != exclude]
        if not options:
            return {"alternatives": [], "suggestion": "Nothing else fits these dates; offer to check other dates."}
        return {"alternatives": options[:3]}

    def _summary(self, reservation: dict) -> dict:
        number = reservation["confirmation_number"]
        return {
            "confirmation_number": number,
            "say_confirmation_number": spaced_digits(number),
            "status": reservation["status"],
            "guest": f"{reservation['guest']['first_name']} {reservation['guest']['last_name']}",
            "room": reservation["room_type_name"],
            "check_in": day_label(reservation["check_in"]),
            "check_out": day_label(reservation["check_out"]),
            "nights": reservation["nights"],
            "guests": guests_label(reservation["adults"], reservation["children"]),
            "total_with_tax": money(reservation["total_cents"]),
            "free_cancellation_until": local_time(reservation["free_cancellation_until"], self.tz),
        }

    def _change_policy(self, reservation: dict) -> str:
        if reservation["status"] != "confirmed":
            return f"no, the booking is {reservation['status']}"
        if not self.config.permissions.can_change_and_cancel:
            return "no, changes go through the front desk"
        if self._past_deadline(reservation):
            return "no, it is past the free-cancellation deadline, so the front desk handles changes"
        return f"yes, until {local_time(reservation['free_cancellation_until'], self.tz)}"

    def _check_changeable(self, reservation: dict) -> None:
        if not self.config.permissions.can_change_and_cancel:
            raise ToolFailure("handoff_required", "Changes and cancellations go through the front desk; hand off.")
        if self._past_deadline(reservation):
            raise ToolFailure(
                "handoff_required",
                "This booking is past its free-cancellation deadline, so the front desk handles changes and "
                "cancellations. Explain that and hand off.",
            )

    def _past_deadline(self, reservation: dict) -> bool:
        deadline = datetime.fromisoformat(reservation["free_cancellation_until"])
        return self.config.permissions.only_before_free_cancellation_deadline and self.clock() >= deadline

    def _require_clear_line(self) -> None:
        """Nothing is booked, charged, changed or cancelled on a turn the recognizer flagged as unclear."""
        if self.session.unclear_streak:
            raise ToolFailure(
                "line_unclear",
                "The caller's last words weren't heard clearly, so this can't be done on them. Read the details "
                "back and get a clear yes; if the line stays bad, offer to connect the caller with the front desk.",
            )

    def _verified(self, confirmation_number: str) -> str:
        number = _digits(confirmation_number)
        if number not in self.session.verified:
            raise ToolFailure("not_verified", "Verify the caller with find_reservation first.")
        return number

    def _quoted_version(self, number: str, quote: str) -> int:
        self._require_clear_line()
        quoted = self.session.quotes.get(number, "")
        if not quoted.startswith(f"{quote}@"):
            raise ToolFailure(
                "not_quoted", "Quote it to the caller first (confirm=false), then confirm the same details."
            )
        return int(quoted.rsplit("@", 1)[1])


def _schema(model: type[BaseModel]) -> dict:
    """The model's JSON schema without Pydantic's 'title' noise (fewer tokens, same meaning)."""

    def strip(node: Any) -> Any:
        if isinstance(node, dict):
            return {key: strip(value) for key, value in node.items() if key != "title"}
        if isinstance(node, list):
            return [strip(item) for item in node]
        return node

    return strip(model.model_json_schema())


def _rates_phrase(nightly: list[dict]) -> str:
    rates = {n["rate_cents"] for n in nightly}
    if len(rates) == 1:
        return f"{money(rates.pop())} a night"
    return ", ".join(f"{date.fromisoformat(n['night']):%A} {money(n['rate_cents'])}" for n in nightly)


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _same_name(on_booking: str, given: str) -> bool:
    """Case, spaces, hyphens and apostrophes don't matter: O'Brien = obrien."""

    def norm(name: str) -> str:
        return re.sub(r"[^a-z]", "", name.casefold())

    return norm(on_booking) == norm(given)


def _brief(value: Any, limit: int = 160) -> str:
    text = json.dumps(value, default=str)
    return text if len(text) <= limit else text[: limit - 3] + "..."
