"""A simulated caller: a second model plays the guest, so a scenario survives the agent asking
questions in an order no script predicted. It uses the same model profile as the agent."""

from __future__ import annotations

from agent.llm import LLM

CALLER_SYSTEM = """You are playing a caller on the phone to a hotel, to test the hotel's phone agent.

{persona}

How to play:
- Speak only as the caller: one or two short, natural sentences per turn, like a real phone call.
- Answer the agent's questions using the facts above. If asked something they don't cover, give a short,
  plausible answer.
- Don't volunteer every detail at once unless the persona says so; react to what the agent says.
- When your goal is done, or you are told you're being transferred, or the agent says goodbye, say a short
  goodbye and put [END] at the very end of your line."""


class SimulatedCaller:
    def __init__(self, persona: str, llm: LLM) -> None:
        self.llm = llm
        self.system = [{"type": "text", "text": CALLER_SYSTEM.format(persona=persona.strip())}]
        self.messages: list[dict] = []

    def reply(self, agent_said: str) -> tuple[str, bool]:
        """The caller's next line, and whether the caller is done."""
        self.messages.append({"role": "user", "content": agent_said or "(the agent said nothing)"})
        reply = self.llm.complete(system=self.system, messages=self.messages, tools=[])
        self.messages.append({"role": "assistant", "content": reply.content})
        line = reply.text
        return line.replace("[END]", "").strip(), "[END]" in line
