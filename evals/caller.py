"""A simulated caller: a second model plays the guest, so a scenario survives the agent asking
questions in an order no script predicted."""

from __future__ import annotations

import anthropic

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
    def __init__(self, persona: str, model: str, client: anthropic.Anthropic | None = None) -> None:
        self.client = client or anthropic.Anthropic(max_retries=3)
        self.model = model
        self.system = CALLER_SYSTEM.format(persona=persona.strip())
        self.messages: list[dict] = []

    def reply(self, agent_said: str) -> tuple[str, bool]:
        """The caller's next line, and whether the caller is done."""
        self.messages.append({"role": "user", "content": agent_said or "(the agent said nothing)"})
        response = self.client.messages.create(
            model=self.model,
            max_tokens=1024,
            system=self.system,
            messages=self.messages,
            output_config={"effort": "low"},
        )
        self.messages.append(
            {"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in response.content]}
        )
        line = " ".join(b.text for b in response.content if b.type == "text").strip()
        done = "[END]" in line
        return line.replace("[END]", "").strip(), done
