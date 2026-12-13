"""Turn PMS values into words the model can say as-is, so it never does arithmetic or date math."""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo


def money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    dollars, rest = divmod(abs(cents), 100)
    return f"{sign}${dollars:,}.{rest:02d}"


def signed_money(cents: int) -> str:
    return f"+{money(cents)}" if cents > 0 else money(cents)


def parse_money(text: str | int | float) -> int | None:
    """'$502.88', '502.88 dollars', '1,005.76' or 502.88 -> cents; None if there is no amount in it."""
    found = re.search(r"\d[\d,]*(?:\.\d+)?", str(text))
    if found is None:
        return None
    try:
        value = Decimal(found.group().replace(",", ""))
    except InvalidOperation:
        return None
    return int((value * 100).to_integral_value())


def spaced_digits(number: str) -> str:
    """'482913' -> '4 8 2, 9 1 3': easier to read back and to hear on a phone line."""
    groups = [number[i : i + 3] for i in range(0, len(number), 3)]
    return ", ".join(" ".join(group) for group in groups)


def day_label(value: str | date) -> str:
    day = date.fromisoformat(value) if isinstance(value, str) else value
    return f"{day:%A}, {day:%B} {day.day}"


def local_time(value: str | datetime, tz: ZoneInfo) -> str:
    """An instant as the hotel's wall-clock time: '3 PM on Wednesday, December 16'."""
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    local = moment.astimezone(tz)
    hour = local.hour % 12 or 12
    clock = f"{hour}:{local.minute:02d}" if local.minute else f"{hour}"
    return f"{clock} {'AM' if local.hour < 12 else 'PM'} on {day_label(local.date())}"


def guests_label(adults: int, children: int) -> str:
    label = f"{adults} adult{'s' if adults != 1 else ''}"
    if children:
        label += f" and {children} child{'ren' if children != 1 else ''}"
    return label
