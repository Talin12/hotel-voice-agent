"""The conversation loop for one call: caller turn in, spoken reply out, tools in between.

The engine doesn't know whether it's driven by a terminal, a test or a phone line: caller turns
come in through caller_said() and caller_silent(), and everything goes out through the channel.

Three things it does that the model doesn't decide:

* Operator notes (an unclear transcript, repeated unclear turns, silence) go in as role "system"
  messages, never mixed into the caller's words, so a caller can't fake one by saying it.
* The conversation is append-only: replies, including thinking blocks, are sent back exactly as
  they came. That is what the model's thinking and the prompt cache both depend on.
* When the model can't be trusted to continue (an API failure, a refusal, a runaway tool loop),
  or the caller still can't be understood after several unclear turns, the engine says a fixed
  line and hands the caller to staff without asking the model.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from .channel import Channel
from .config import PropertyConfig
from .handoff import Handoff
from .llm import LLM, LLMError
from .prompt import render_call_context, system_blocks
from .session import CallSession
from .tools import Toolbox


class Agent:
    def __init__(
        self,
        *,
        config: PropertyConfig,
        llm: LLM,
        toolbox: Toolbox,
        session: CallSession,
        channel: Channel,
        handoff: Handoff,
        static_prompt: str,
        now: datetime | None = None,
    ) -> None:
        self.config = config
        self.llm = llm
        self.toolbox = toolbox
        self.session = session
        self.channel = channel
        self.handoff = handoff
        call_context = render_call_context(config, now or datetime.now(timezone.utc), session.caller_number)
        self.system = system_blocks(static_prompt, call_context)
        self.tools = toolbox.definitions()
        self.messages: list[dict] = []

    def greet(self) -> None:
        self._say(self.config.agent.greeting)

    def caller_said(
        self, text: str, confidence: float | None = None, heard: str | None = None, unheard: str | None = None
    ) -> None:
        """One caller turn. `confidence` is the speech recognizer's score, when there is one.

        `heard` and `unheard` are set when the caller talked over June: the part of her reply that was
        spoken before she stopped, and the part the caller never heard (the rest of that line, and any
        lines of the turn that were never spoken).
        """
        if self.session.ended:
            return
        unclear = confidence is not None and confidence < self.config.speech.low_confidence_below
        self.session.unclear_streak = self.session.unclear_streak + 1 if unclear else 0
        self.session.silence_streak = 0
        self.session.log("caller_said", text=text, confidence=confidence)
        self.messages.append({"role": "user", "content": text})
        if heard is not None or unheard:
            # The conversation keeps June's whole reply; the model must know the caller didn't hear all of it.
            self.session.log("caller_cut_in", heard=heard or "", unheard=unheard or "")
            note = "The caller talked over you, so you stopped speaking."
            note += f' They heard you say: "{heard}".' if heard else " They didn't hear any of your last reply."
            if unheard:
                note += f' They did NOT hear: "{unheard}".'
            note += " Answer what they just said; repeat something they missed only if it still matters."
            self._note(note)
        if unclear and self.session.unclear_streak >= self.config.handoff.hand_off_after_unclear_turns:
            # The model has had its chances; a person on the line will do better than another guess.
            self._hand_off_without_model("the caller couldn't be understood", self.config.handoff.unclear_line)
            return
        if unclear:
            note = f"The caller's last turn was transcribed with low confidence ({confidence:.2f}); words may be wrong."
            if self.session.unclear_streak > self.config.handoff.max_unclear_turns:
                note += (
                    " The caller has been hard to understand for several turns in a row: offer to connect them with "
                    f"{self._default_department_label()} now."
                )
            self._note(note)
        self._respond()

    def caller_silent(self) -> None:
        """The caller said nothing for a while."""
        if self.session.ended:
            return
        self.session.silence_streak += 1
        self.session.log("caller_silent", streak=self.session.silence_streak)
        self.messages.append({"role": "user", "content": "(silence)"})
        if self.session.silence_streak >= 2:
            self._note(
                "The caller is still silent. Say you'll end the call, invite them to call back, and call end_call."
            )
        else:
            self._note("The caller said nothing for about ten seconds. Check whether they're still there.")
        self._respond()

    # ------------------------------------------------------------------ internals

    def _respond(self) -> None:
        for _ in range(self.config.llm.max_tool_rounds + 1):  # +1: the answer after the last tool round
            line = self._open_line()
            try:
                reply = self.llm.complete(
                    system=self.system, messages=self.messages, tools=self.tools,
                    **({"on_text": line.write} if line else {}),
                )  # fmt: skip
            except LLMError as exc:
                if line:
                    line.close()
                self.session.log("llm_error", kind=exc.kind, message=str(exc))
                self._hand_off_without_model(f"the language model is unavailable ({exc.kind})")
                return
            self.messages.append({"role": "assistant", "content": reply.content})
            self.session.log(
                "llm_reply", stop_reason=reply.stop_reason, ms=reply.latency_ms, first_text_ms=reply.first_text_ms,
                usage=reply.usage,
            )  # fmt: skip
            self.channel.show(f"model replied in {reply.latency_ms} ms{_cache_note(reply.usage)}")

            # Spoken before any tools run: "One moment" covers the wait.
            if line:
                line.close()
                if reply.text:
                    self.session.log("agent_said", text=reply.text)
            elif reply.text:
                self._say(reply.text)
            if reply.stop_reason == "refusal":
                self._hand_off_without_model("the language model declined to answer")
                return
            if not reply.tool_calls:
                return

            results = []
            for call in reply.tool_calls:
                if reply.stop_reason == "max_tokens":  # the call's input may be cut short: don't run it
                    result, failed = {"error": "cut_off", "message": "Your reply was cut off. Try again."}, True
                else:
                    result, failed = self.toolbox.run(call["name"], call.get("input") or {})
                block = {"type": "tool_result", "tool_use_id": call["id"], "content": json.dumps(result)}
                if failed:
                    block["is_error"] = True
                results.append(block)
            self.messages.append({"role": "user", "content": results})
            if self.session.ended:  # transferred or hung up
                return
        self._hand_off_without_model("too many steps in one turn")

    def _hand_off_without_model(self, reason: str, line: str | None = None) -> None:
        """Say a fixed line and get the caller to a person, without asking the model anything."""
        self.session.log("automatic_handoff", reason=reason)
        self._say(line or self.config.agent.fallback_line)
        last_words = next(
            (m["content"] for m in reversed(self.messages) if m["role"] == "user" and isinstance(m["content"], str)),
            "",
        )
        department = self.handoff.default_department
        result = self.handoff.hand_off(
            self.session, department, f"automatic hand-off: {reason}",
            f"The AI agent couldn't continue ({reason}). The caller's last words: {last_words!r}.", None,
        )  # fmt: skip
        if result["status"] == "message_taken":
            self._say(
                f"{self._default_department_label().capitalize()} is closed right now, so I've passed your details "
                "on and they'll call you back when they open. I'm sorry about that, and thank you for calling."
            )
            self.session.end("automatic hand-off: message taken")

    def _open_line(self) -> _SpokenLine | None:
        """A line June speaks while the model is still writing it, if both the model and the channel can."""
        if getattr(self.llm, "can_stream", False) and hasattr(self.channel, "stream_line"):
            return _SpokenLine(self.channel.stream_line())
        return None

    def _note(self, text: str) -> None:
        self.messages.append({"role": "system", "content": text})
        self.session.log("operator_note", text=text)

    def _say(self, text: str) -> None:
        self.channel.say(text)
        self.session.log("agent_said", text=text)

    def _default_department_label(self) -> str:
        return self.config.handoff.departments[self.handoff.default_department].label


# A sentence ends at . ! or ? followed by a space, except after a title like "Mr." A number like
# $1,005.76 has no space after its point, so it isn't split.
_SENTENCE_END = re.compile(r"(?<!\bMr)(?<!\bMrs)(?<!\bMs)(?<!\bDr)(?<!\bSt)[.!?][\"')]*\s+")


class _SpokenLine:
    """The model's text as it streams in, passed to the voice a whole sentence at a time.

    Whole sentences, because the voice needs a sentence's punctuation to say it naturally; as soon as
    each one is complete, because the caller hears the first sentence while the model is still
    writing the rest (or deciding which tool to call next).
    """

    def __init__(self, writer) -> None:
        self.writer = writer
        self.buffer = ""

    def write(self, text: str) -> None:
        self.buffer += text
        while match := _SENTENCE_END.search(self.buffer):
            sentence, self.buffer = self.buffer[: match.end()], self.buffer[match.end() :]
            if sentence.strip():
                self.writer.send(sentence)

    def close(self) -> None:
        if self.buffer.strip():
            self.writer.send(self.buffer)
        self.buffer = ""
        self.writer.close()


def _cache_note(usage: dict) -> str:
    read, written = usage.get("cache_read_input_tokens", 0), usage.get("cache_creation_input_tokens", 0)
    if not (read or written):
        return ""
    return f", {read:,} prompt tokens from cache" + (f", {written:,} newly cached" if written else "")
