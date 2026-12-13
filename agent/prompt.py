"""What the model is told: a static system prompt plus a short per-call context block.

The static prompt is identical for every call to a hotel (persona, rules, hand-off reasons, the
knowledge base contents), so it is cached. Anything that changes per call (today's date, the time,
the caller ID, which departments are open) goes in a second block after the cache breakpoint.
Putting the date inside the static prompt would make every call miss the cache.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .config import PropertyConfig
from .kb import KnowledgeBase

_templates = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "prompts"),
    undefined=StrictUndefined,  # a missing value is an error at startup, not a blank in the prompt
    trim_blocks=True,
    lstrip_blocks=True,
)


def render_system_prompt(config: PropertyConfig, kb: KnowledgeBase) -> str:
    return _templates.get_template("system.md.j2").render(
        property=config.property,
        agent=config.agent,
        permissions=config.permissions,
        handoff=config.handoff,
        kb_contents=kb.table_of_contents(),
    )


def render_call_context(config: PropertyConfig, now: datetime, caller_number: str | None) -> str:
    local = now.astimezone(config.property.tz)
    lines = [
        f"Today is {local:%A}, {local:%B} {local.day}, {local.year}. The time at the hotel is {_clock(local)}.",
        f"Caller ID: {caller_number}." if caller_number else "Caller ID: not available.",
    ]
    for department in config.handoff.departments.values():
        if department.is_open(local):
            lines.append(f"{department.label} is open now ({department.describe_hours()}).")
        else:
            opening = department.next_opening(local)
            when = f"opens {describe_when(opening, local)}" if opening else "has no opening hours set"
            lines.append(f"{department.label} is closed now and {when}.")
    return "# This call\n" + "\n".join(f"- {line[0].upper()}{line[1:]}" for line in lines)


def system_blocks(static_prompt: str, call_context: str) -> list[dict]:
    """The `system` parameter: a cache breakpoint after the static part, the call context after it."""
    return [
        {"type": "text", "text": static_prompt, "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": call_context},
    ]


def describe_when(moment: datetime, local_now: datetime) -> str:
    """'today at 9 AM', 'tomorrow at 9 AM' or 'Monday at 9 AM'."""
    if moment.date() == local_now.date():
        day = "today"
    elif moment.date() == local_now.date() + timedelta(days=1):
        day = "tomorrow"
    else:
        day = f"{moment:%A}"
    return f"{day} at {_clock(moment)}"


def _clock(moment: datetime) -> str:
    suffix = "AM" if moment.hour < 12 else "PM"
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d} {suffix}" if moment.minute else f"{hour} {suffix}"
