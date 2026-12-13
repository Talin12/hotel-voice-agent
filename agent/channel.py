"""The call channel: how the agent speaks, takes a card, and transfers a call.

The engine and tools only talk to this interface, so the same conversation runs over the
terminal (cli.py), in tests (a scripted channel), or on a phone line. For a phone line the
channel would wrap telephony and speech: text-to-speech for say(), DTMF capture such as
Twilio <Pay> for capture_card(), and a warm transfer for transfer().
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class CapturedCard:
    """What comes back from secure capture: a gateway token, never the card number."""

    token: str
    brand: str
    last4: str


class Channel(Protocol):
    def say(self, text: str) -> None:
        """Speak to the caller."""

    def capture_card(self, amount: str) -> CapturedCard | None:
        """Collect a card on the secure channel and tokenize it with the gateway directly.

        The card number never passes through the model, the transcript or the logs. Returns None
        if the caller gives up or no valid card is entered."""

    def transfer(self, department: str, number: str, summary: str) -> None:
        """Hand the live call to staff, with a summary so the caller doesn't repeat themselves."""

    def show(self, event: str) -> None:
        """Operator-facing trace (tool calls, latencies). Never spoken."""
