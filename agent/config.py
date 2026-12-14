"""Per-property agent configuration: load properties/<id>/property.yaml and validate it.

Validation happens at startup, so a typo in a hotel's config (an unknown timezone, malformed
opening hours, an effort level the model doesn't support) stops the agent before a call
rather than in the middle of one.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

PROPERTIES_DIR = Path(__file__).parent.parent / "properties"

_DAY_KEYS = {
    "mon": [0], "tue": [1], "wed": [2], "thu": [3], "fri": [4], "sat": [5], "sun": [6],
    "weekdays": [0, 1, 2, 3, 4], "weekends": [5, 6], "daily": [0, 1, 2, 3, 4, 5, 6],
}  # fmt: skip
_DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


class PropertyInfo(BaseModel):
    id: str
    name: str
    description: str
    timezone: str

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError) as exc:  # ZoneInfoNotFoundError is a KeyError
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


class Persona(BaseModel):
    name: str
    greeting: str
    fallback_line: str
    languages: list[str] = Field(min_length=1)


class LLMSettings(BaseModel):
    """The model profile in use: one of `llm.profiles` merged with the shared `llm` settings."""

    profile: str
    provider: Literal["anthropic", "openai_compatible"]
    model: str
    effort: Literal["low", "medium", "high"] = "medium"  # Claude only
    # Claude only. "disabled" answers without thinking first: on a phone line that is the difference
    # between June speaking after about half a second or after more than a second. Allowed on Haiku 5.5
    # at effort high or below.
    thinking: Literal["adaptive", "disabled"] = "adaptive"
    base_url: str | None = None  # openai_compatible only: the chat-completions API root
    api_key_env: str | None = None  # the environment variable holding the key; none for a local server
    max_tokens: int = Field(ge=256)
    timeout_seconds: float = Field(gt=0)
    max_tool_rounds: int = Field(ge=1, le=20)

    @model_validator(mode="after")
    def _base_url_when_needed(self) -> LLMSettings:
        if self.provider == "openai_compatible" and not self.base_url:
            raise ValueError(f"LLM profile {self.profile!r}: an openai_compatible provider needs a base_url")
        return self


class SpeechSettings(BaseModel):
    low_confidence_below: float = Field(ge=0, le=1)


class VoiceSettings(BaseModel):
    """How June sounds in the browser console."""

    provider: Literal["cartesia", "browser"]  # "browser": Chrome's built-in voices, no key needed
    api_key_env: str | None = None
    model: str | None = None
    voice_id: str | None = None
    language: str = "en"
    speed: float = Field(default=1.0, ge=0.6, le=1.5)

    @model_validator(mode="after")
    def _complete(self) -> VoiceSettings:
        if self.provider == "cartesia" and not (self.api_key_env and self.model):
            raise ValueError("the cartesia voice needs api_key_env and model")
        return self


class ListeningSettings(BaseModel):
    """How the browser console hears the caller, and when the caller may talk over June."""

    provider: Literal["deepgram", "browser"]  # "browser": Chrome's built-in recognizer, no key needed
    api_key_env: str | None = None
    model: str | None = None
    language: str = "en"
    endpointing_ms: int = Field(default=300, ge=10, le=2000)  # the pause that ends a phrase
    utterance_end_ms: int = Field(default=1000, ge=1000, le=5000)  # a backup end-of-turn detector
    barge_in: bool = True  # the caller can cut June off by talking
    backchannels: list[str] = Field(default_factory=list)  # said while June talks, these don't cut her off
    silence_seconds: float = Field(default=9, ge=3, le=60)  # a quiet line this long gets a "still there?"

    @model_validator(mode="after")
    def _complete(self) -> ListeningSettings:
        if self.provider == "deepgram" and not (self.api_key_env and self.model):
            raise ValueError("deepgram listening needs api_key_env and model")
        return self


class ServiceSettings(BaseModel):
    pms_url: str
    payments_url: str
    timeout_seconds: float = Field(gt=0)
    payment_timeout_seconds: float = Field(gt=0)
    payment_reconcile_seconds: float = Field(ge=0)


class Permissions(BaseModel):
    can_book: bool
    max_rooms_per_call: int = Field(ge=1)
    can_change_and_cancel: bool
    only_before_free_cancellation_deadline: bool
    max_deposit_attempts: int = Field(ge=1)
    max_failed_verifications: int = Field(ge=1)


class Department(BaseModel):
    label: str
    transfer_number: str
    hours: dict[str, str]

    @field_validator("hours")
    @classmethod
    def _valid_hours(cls, hours: dict[str, str]) -> dict[str, str]:
        for key, span in hours.items():
            if key not in _DAY_KEYS:
                raise ValueError(f"unknown day key {key!r}; use one of {sorted(_DAY_KEYS)}")
            _parse_span(span)
        return hours

    def _span_on(self, weekday: int) -> tuple[time, time] | None:
        span = None
        for key, value in self.hours.items():  # later, more specific keys win
            if weekday in _DAY_KEYS[key]:
                span = _parse_span(value)
        return span

    def is_open(self, local_now: datetime) -> bool:
        span = self._span_on(local_now.weekday())
        return span is not None and span[0] <= local_now.time() < span[1]

    def next_opening(self, local_now: datetime) -> datetime | None:
        for offset in range(8):
            day = (local_now + timedelta(days=offset)).date()
            span = self._span_on(day.weekday())
            if span is None:
                continue
            opening = datetime.combine(day, span[0], tzinfo=local_now.tzinfo)
            if opening > local_now:
                return opening
        return None

    def describe_hours(self) -> str:
        parts = []
        for key, span in self.hours.items():
            opens, closes = _parse_span(span)
            days = {"daily": "every day", "weekdays": "Monday to Friday", "weekends": "Saturday and Sunday"}.get(
                key, _DAY_NAMES[_DAY_KEYS[key][0]]
            )
            parts.append(f"{_clock(opens)} to {_clock(closes)} {days}")
        return ", ".join(parts)


class HandoffSettings(BaseModel):
    departments: dict[str, Department] = Field(min_length=1)
    max_unclear_turns: int = Field(ge=1)  # after this many in a row, the model is told to offer staff
    hand_off_after_unclear_turns: int = Field(ge=2)  # after this many, the engine hands off by itself
    unclear_line: str  # what the agent says when it hands off because it can't understand the caller
    hand_off_when: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _limits_in_order(self) -> HandoffSettings:
        if self.hand_off_after_unclear_turns <= self.max_unclear_turns:
            raise ValueError("hand_off_after_unclear_turns must be larger than max_unclear_turns")
        return self


class PropertyConfig(BaseModel):
    property: PropertyInfo
    agent: Persona
    llm: LLMSettings
    speech: SpeechSettings
    voice: VoiceSettings
    listening: ListeningSettings
    services: ServiceSettings
    permissions: Permissions
    handoff: HandoffSettings
    kb_dir: Path


def load_property(
    property_id: str, properties_dir: Path = PROPERTIES_DIR, llm_profile: str | None = None
) -> PropertyConfig:
    """Load a hotel's config. `llm_profile` picks a model profile other than the one in `llm.use`
    (the CLI and evals pass the LLM_PROFILE environment variable)."""
    folder = properties_dir / property_id
    with open(folder / "property.yaml") as fh:
        raw = yaml.safe_load(fh)
    raw["llm"] = _resolve_llm_profile(raw["llm"], llm_profile)
    config = PropertyConfig.model_validate({**raw, "kb_dir": folder / "kb"})
    if config.property.id != property_id:
        raise ValueError(f"{folder}/property.yaml says id {config.property.id!r}, expected {property_id!r}")
    return config


def _resolve_llm_profile(llm: dict, override: str | None) -> dict:
    """Shared settings plus the chosen profile's provider and model."""
    profiles = llm.get("profiles", {})
    name = override or llm.get("use")
    if name not in profiles:
        raise ValueError(f"LLM profile {name!r} isn't defined; choose one of {sorted(profiles)}")
    shared = {key: value for key, value in llm.items() if key not in ("use", "profiles")}
    return {**shared, **profiles[name], "profile": name}


def _parse_span(span: str) -> tuple[time, time]:
    opens, _, closes = span.partition("-")
    start, end = time.fromisoformat(opens.strip()), time.fromisoformat(closes.strip())
    if end <= start:
        raise ValueError(f"opening hours {span!r} must close after they open")
    return start, end


def _clock(moment: time) -> str:
    suffix = "AM" if moment.hour < 12 else "PM"
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d} {suffix}" if moment.minute else f"{hour} {suffix}"
