"""The model behind the agent, behind a one-method seam.

The engine needs one thing from a model: given the system prompt, the conversation and the
tools, the next reply (text and/or tool calls). AnthropicLLM provides it with Claude; the tests
use a scripted stand-in. Another provider is one more class here plus an entry in PROVIDERS,
selected by `llm.provider` in the property config.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Protocol

from .config import LLMSettings


@dataclass
class Reply:
    content: list[dict]  # the content blocks exactly as returned, thinking blocks included
    stop_reason: str
    usage: dict = field(default_factory=dict)
    latency_ms: int = 0

    @property
    def text(self) -> str:
        return " ".join(b["text"].strip() for b in self.content if b["type"] == "text" and b["text"].strip())

    @property
    def tool_calls(self) -> list[dict]:
        return [b for b in self.content if b["type"] == "tool_use"]


class LLMError(Exception):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind


class LLM(Protocol):
    def check(self) -> None:
        """Raise LLMError if the model can't be reached with the configured credentials."""

    def complete(self, *, system: list[dict], messages: list[dict], tools: list[dict]) -> Reply: ...


class AnthropicLLM:
    def __init__(self, settings: LLMSettings, client=None) -> None:
        import anthropic  # imported here so the rest of the agent (and its tests) don't need it

        self._sdk = anthropic
        self.settings = settings
        # Credentials come from the environment: ANTHROPIC_API_KEY, or an `ant auth login` profile.
        # The SDK retries transient failures (429, 5xx, connection errors) twice on its own.
        try:
            self.client = client or anthropic.Anthropic(timeout=settings.timeout_seconds, max_retries=2)
        except anthropic.AnthropicError as exc:  # e.g. a configured `ant` profile that can't be read
            raise LLMError("auth", str(exc)) from exc

    def check(self) -> None:
        """Prove the credentials work before a call starts. Listing models is free."""
        self._call(lambda: self.client.models.list(limit=1))

    def complete(self, *, system: list[dict], messages: list[dict], tools: list[dict]) -> Reply:
        started = time.monotonic()
        response = self._call(
            lambda: self.client.messages.create(
                model=self.settings.model,
                max_tokens=self.settings.max_tokens,
                system=system,
                tools=tools,
                messages=messages,
                output_config={"effort": self.settings.effort},
                # Automatic caching of the growing conversation. Together with the marker on the
                # static system prompt, each turn re-reads everything before it from cache.
                cache_control={"type": "ephemeral"},
            )
        )
        return Reply(
            content=[block.model_dump(exclude_none=True) for block in response.content],
            stop_reason=response.stop_reason or "end_turn",
            usage=response.usage.model_dump(exclude_none=True),
            latency_ms=round((time.monotonic() - started) * 1000),
        )

    def _call(self, request):
        """Run one SDK request, turning every way it can fail into an LLMError the engine handles."""
        sdk = self._sdk
        try:
            return request()
        except sdk.AuthenticationError as exc:
            raise LLMError("auth", "Claude rejected the credentials; check ANTHROPIC_API_KEY") from exc
        except sdk.PermissionDeniedError as exc:
            raise LLMError("permission", exc.message) from exc
        except sdk.RateLimitError as exc:
            raise LLMError("rate_limited", exc.message) from exc
        except sdk.BadRequestError as exc:
            raise LLMError("bad_request", exc.message) from exc
        except sdk.APIStatusError as exc:
            raise LLMError("api_error", f"HTTP {exc.status_code}: {exc.message}") from exc
        except sdk.APIConnectionError as exc:
            raise LLMError("unreachable", str(exc)) from exc
        except sdk.AnthropicError as exc:
            raise LLMError("client", str(exc)) from exc
        except TypeError as exc:
            # With no credentials at all the SDK raises a bare TypeError, not one of its own errors.
            if "authentication method" not in str(exc):
                raise
            raise LLMError("auth", "No Claude credentials: set ANTHROPIC_API_KEY or run `ant auth login`") from exc


PROVIDERS = {"anthropic": AnthropicLLM}


def build_llm(settings: LLMSettings) -> LLM:
    return PROVIDERS[settings.provider](settings)
