"""Hotel data and business rules owned by the PMS, loaded and validated from hotel.yaml."""

from __future__ import annotations

from datetime import time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, Field, field_validator

DEFAULT_HOTEL_PATH = Path(__file__).with_name("hotel.yaml")


class DepositRule(BaseModel):
    room_types: list[str] = []  # these room types always need a deposit
    min_nights: int | None = None  # so does any stay of at least this many nights


class Rules(BaseModel):
    timezone: str
    check_in_time: time
    check_out_time: time
    tax_percent: Decimal
    free_cancellation_hours: int = Field(ge=0)
    max_nights: int = Field(ge=1)
    booking_horizon_days: int = Field(ge=1)
    hold_minutes: int = Field(ge=1)
    deposit: DepositRule

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)  # a typo fails at startup, not mid-call
        except (KeyError, ValueError) as exc:  # ZoneInfoNotFoundError is a KeyError
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


class RoomTypeSpec(BaseModel):
    code: str
    name: str
    beds: str
    max_occupancy: int = Field(ge=1)
    description: str
    weekday_rate: int = Field(gt=0)  # whole dollars
    weekend_rate: int = Field(gt=0)
    rooms: list[str] = Field(min_length=1)


class HotelData(BaseModel):
    name: str
    rules: Rules
    room_types: list[RoomTypeSpec] = Field(min_length=1)


def load_hotel(path: str | Path = DEFAULT_HOTEL_PATH) -> HotelData:
    with open(path) as fh:
        return HotelData.model_validate(yaml.safe_load(fh))
