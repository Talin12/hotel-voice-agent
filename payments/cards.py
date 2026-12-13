"""The sandbox cards this mock gateway accepts, and what each one makes happen.

Real card numbers are refused: only the numbers below can be tokenized.
"""

from __future__ import annotations

from dataclasses import dataclass

DECLINE_CODES = ("card_declined", "insufficient_funds", "expired_card", "incorrect_cvc")
OUTCOMES = ("succeed", "slow", *DECLINE_CODES)


@dataclass(frozen=True)
class SandboxCard:
    brand: str
    outcome: str  # "succeed", "slow", or one of DECLINE_CODES
    note: str


SANDBOX_CARDS: dict[str, SandboxCard] = {
    "4242424242424242": SandboxCard("visa", "succeed", "Approved"),
    "5555555555554444": SandboxCard("mastercard", "succeed", "Approved"),
    "4000000000000002": SandboxCard("visa", "card_declined", "Declined, no reason given"),
    "4000000000009995": SandboxCard("visa", "insufficient_funds", "Declined: insufficient funds"),
    "4000000000000069": SandboxCard("visa", "expired_card", "Declined: the issuer says the card expired"),
    "4000000000000127": SandboxCard("visa", "incorrect_cvc", "Declined: wrong security code"),
    "4000000000007775": SandboxCard("visa", "slow", "Approved, but the processor answers late: a timeout drill"),
}


def luhn_valid(number: str) -> bool:
    """The checksum every real card number satisfies; it catches most single-digit typos."""
    total = 0
    for position, digit in enumerate(int(d) for d in reversed(number)):
        if position % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0
