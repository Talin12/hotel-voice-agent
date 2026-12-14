"""Stand-ins for the model and the phone line, so the agent can be tested without an API key."""

from __future__ import annotations

import copy

from agent.channel import CapturedCard
from agent.llm import Reply


class ScriptedLLM:
    """Returns pre-written replies in order and records every request it was sent."""

    def __init__(self, *replies: Reply | Exception) -> None:
        self.replies = list(replies)
        self.requests: list[dict] = []

    def check(self) -> None:
        pass

    def complete(self, *, system: list[dict], messages: list[dict], tools: list[dict]) -> Reply:
        self.requests.append({"system": system, "messages": copy.deepcopy(messages), "tools": tools})
        if not self.replies:
            raise AssertionError("the model was called more times than the test scripted")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def says(text: str) -> Reply:
    return Reply(content=[{"type": "text", "text": text}], stop_reason="end_turn")


def calls(name: str, *, text: str | None = None, tool_id: str = "toolu_1", **tool_input) -> Reply:
    content = [{"type": "text", "text": text}] if text else []
    content.append({"type": "tool_use", "id": tool_id, "name": name, "input": tool_input})
    return Reply(content=content, stop_reason="tool_use")


class RecordingChannel:
    """A phone line that records what the agent said and enters scripted cards on the keypad."""

    def __init__(self) -> None:
        self.said: list[str] = []
        self.trace: list[str] = []
        self.transfers: list[tuple[str, str, str]] = []
        self.cards: list[str] = []  # card numbers the caller will key in, in order
        self.payments = None  # set by the test: secure capture tokenizes with the gateway directly
        self.before_card_returns = None  # optional hook, e.g. to let time pass at the keypad

    def say(self, text: str) -> None:
        self.said.append(text)

    def show(self, event: str) -> None:
        self.trace.append(event)

    def transfer(self, department: str, number: str, summary: str) -> None:
        self.transfers.append((department, number, summary))

    def capture_card(self, amount: str) -> CapturedCard | None:
        if not self.cards:
            return None
        token = self.payments.tokenize(self.cards.pop(0), 12, 2030, "123")
        if self.before_card_returns:
            self.before_card_returns()
        return CapturedCard(token=token["id"], brand=token["brand"], last4=token["last4"])


class StreamingLLM(ScriptedLLM):
    """Like ScriptedLLM, but streams each reply's text in small pieces, as the real model does."""

    can_stream = True

    def complete(self, *, system, messages, tools, on_text=None) -> Reply:
        reply = super().complete(system=system, messages=messages, tools=tools)
        if on_text:
            for block in reply.content:
                if block["type"] == "text":
                    for start in range(0, len(block["text"]), 7):  # deliberately splits words and sentences
                        on_text(block["text"][start : start + 7])
        return reply
