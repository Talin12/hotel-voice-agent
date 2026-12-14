"""The model behind the agent, behind a one-method seam.

The engine needs one thing from a model: given the system prompt, the conversation and the
tools, the next reply (text and/or tool calls). The engine speaks Anthropic's message format
(content blocks, tool_use and tool_result, role "system" notes). AnthropicLLM sends it to Claude
as is; OpenAICompatibleLLM translates it for any chat-completions API with OpenAI-style tool
calling (Mistral, a local Ollama model, and others); the tests use a scripted stand-in. Which one
runs is the `llm` profile in the property config.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from .config import LLMSettings


@dataclass
class Reply:
    content: list[dict]  # the content blocks exactly as returned, thinking blocks included
    stop_reason: str
    usage: dict = field(default_factory=dict)
    latency_ms: int = 0
    first_text_ms: int | None = None  # when streamed: how long until the first word arrived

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

    def complete(self, *, system: list[dict], messages: list[dict], tools: list[dict]) -> Reply:
        """The model's next reply. A model whose class sets `can_stream = True` also accepts
        `on_text`, called with each piece of the reply's text as it's written."""


class AnthropicLLM:
    can_stream = True  # complete() takes on_text, so speech can start before the reply is finished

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
        """A tiny request before the call starts. Unlike listing models, it also proves the account
        has credit and the model name is right."""
        self._call(
            lambda: self.client.messages.create(
                model=self.settings.model, max_tokens=16, messages=[{"role": "user", "content": "Say OK."}]
            )
        )

    def complete(
        self,
        *,
        system: list[dict],
        messages: list[dict],
        tools: list[dict],
        on_text: Callable[[str], None] | None = None,
    ) -> Reply:
        started = time.monotonic()
        first_text: list[float] = []
        request = dict(
            model=self.settings.model,
            max_tokens=self.settings.max_tokens,
            system=system,
            messages=messages,
            output_config={"effort": self.settings.effort},
            **({"thinking": {"type": "disabled"}} if self.settings.thinking == "disabled" else {}),
            # Automatic caching of the growing conversation. Together with the marker on the
            # static system prompt, each turn re-reads everything before it from cache.
            cache_control={"type": "ephemeral"},
            **({"tools": tools} if tools else {}),
        )

        def streamed():
            # The same request, streamed: each piece of text goes out as soon as it's written, while
            # the model may still be writing the rest of the reply or the tool call that follows.
            with self.client.messages.stream(**request) as stream:
                for text in stream.text_stream:
                    if not first_text:
                        first_text.append(time.monotonic())
                    on_text(text)
                return stream.get_final_message()

        response = self._call(streamed if on_text else lambda: self.client.messages.create(**request))
        return Reply(
            content=[block.model_dump(exclude_none=True) for block in response.content],
            stop_reason=response.stop_reason or "end_turn",
            usage=response.usage.model_dump(exclude_none=True),
            latency_ms=round((time.monotonic() - started) * 1000),
            first_text_ms=round((first_text[0] - started) * 1000) if first_text else None,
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


class OpenAICompatibleLLM:
    """Any chat-completions API with OpenAI-style tool calling: Mistral, Ollama, Groq and others.

    Two differences from the Claude path, both deliberate:
    * Thinking blocks don't exist here, so there is nothing to replay.
    * Operator notes are attached to the caller turn they follow, clearly marked, because not every
      provider accepts a system message mid-conversation. That makes them spoofable by a caller who
      reads one out, which the Claude path's role "system" notes are not.
    """

    RETRYABLE = {429, 500, 502, 503, 504}

    def __init__(
        self, settings: LLMSettings, http: httpx.Client | None = None, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        self.settings = settings
        self.sleep = sleep
        key = os.environ.get(settings.api_key_env, "") if settings.api_key_env else ""
        if settings.api_key_env and not key:
            raise LLMError("auth", f"set {settings.api_key_env} (in .env) for the {settings.profile!r} model profile")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.http = http or httpx.Client(base_url=settings.base_url, headers=headers, timeout=settings.timeout_seconds)

    def check(self) -> None:
        """A one-line completion: proves the key, the plan (listing models works without one) and the model."""
        body = {"model": self.settings.model, "max_tokens": 5, "messages": [{"role": "user", "content": "Say OK."}]}
        self._request("POST", "/chat/completions", json=body)

    def complete(self, *, system: list[dict], messages: list[dict], tools: list[dict]) -> Reply:
        started = time.monotonic()
        body = {
            "model": self.settings.model,
            "max_tokens": self.settings.max_tokens,
            "messages": to_chat_messages(system, messages),
        }
        if tools:
            body["tools"] = [
                {"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                  "parameters": t["input_schema"]}}
                for t in tools
            ]  # fmt: skip
        data = self._request("POST", "/chat/completions", json=body)
        return from_chat_completion(data, latency_ms=round((time.monotonic() - started) * 1000))

    def _request(self, method: str, path: str, **kwargs) -> dict:
        """Retries rate limits and server errors a few times, waiting as the provider asks."""
        for attempt in range(4):
            try:
                response = self.http.request(method, path, **kwargs)
            except httpx.TimeoutException as exc:
                if attempt < 3:
                    continue
                raise LLMError("unreachable", f"{self.settings.base_url} timed out") from exc
            except httpx.TransportError as exc:
                raise LLMError("unreachable", f"can't reach {self.settings.base_url}: {exc}") from exc
            if response.status_code in self.RETRYABLE and attempt < 3:
                self.sleep(min(_retry_after(response, default=2**attempt), 20))
                continue
            if response.status_code in (401, 403):
                raise LLMError(
                    "auth", f"{self.settings.profile!r} profile rejected the credentials ({response.status_code})"
                )
            if response.status_code == 402:
                raise LLMError(
                    "billing", f"the key works but its account has no active plan or budget: {response.text[:200]}"
                )
            if response.status_code == 429:
                raise LLMError("rate_limited", response.text[:300])
            if response.status_code >= 400:
                kind = "api_error" if response.status_code >= 500 else "bad_request"
                raise LLMError(kind, f"HTTP {response.status_code}: {response.text[:300]}")
            return response.json()
        raise AssertionError("unreachable")


def to_chat_messages(system: list[dict], messages: list[dict]) -> list[dict]:
    """The engine's conversation (Anthropic format) as chat-completions messages."""
    chat: list[dict] = [{"role": "system", "content": "\n\n".join(block["text"] for block in system)}]
    tool_names: dict[str, str] = {}
    for message in messages:
        role, content = message["role"], message["content"]
        if role == "system":  # an operator note: attach it to the caller turn it follows
            note = f"[Phone system note, not said by the caller: {content}]"
            if chat[-1]["role"] == "user":
                chat[-1]["content"] += "\n\n" + note
            else:
                chat.append({"role": "user", "content": note})
        elif role == "user" and isinstance(content, str):
            chat.append({"role": "user", "content": content})
        elif role == "user":  # tool results
            for block in content:
                if block["type"] == "tool_result":
                    call_id = block["tool_use_id"]
                    name = tool_names.get(call_id, "")
                    chat.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": block["content"]})
        else:
            text = " ".join(b["text"] for b in content if b["type"] == "text")
            calls = [b for b in content if b["type"] == "tool_use"]
            entry: dict = {"role": "assistant", "content": text}
            if calls:
                entry["tool_calls"] = [
                    {
                        "id": c["id"],
                        "type": "function",
                        "function": {"name": c["name"], "arguments": json.dumps(c["input"])},
                    }
                    for c in calls
                ]
                tool_names.update({c["id"]: c["name"] for c in calls})
            chat.append(entry)
    return chat


def from_chat_completion(data: dict, latency_ms: int = 0) -> Reply:
    """A chat-completions response as the engine's Reply (Anthropic-style content blocks)."""
    choice = data["choices"][0]
    message = choice["message"]
    blocks: list[dict] = []
    text = _strip_thinking(_text_of(message.get("content")))
    if text:
        blocks.append({"type": "text", "text": text})
    for index, call in enumerate(message.get("tool_calls") or []):
        arguments = call["function"].get("arguments") or "{}"
        try:
            tool_input = json.loads(arguments) if isinstance(arguments, str) else arguments
        except json.JSONDecodeError:
            tool_input = {}  # the tool layer reports the missing fields back to the model
        blocks.append({"type": "tool_use", "id": call.get("id") or f"call_{index}",
                       "name": call["function"]["name"], "input": tool_input})  # fmt: skip
    finish = choice.get("finish_reason")
    stop = {"length": "max_tokens", "content_filter": "refusal"}.get(finish, "end_turn")
    if stop == "end_turn" and any(b["type"] == "tool_use" for b in blocks):
        stop = "tool_use"
    usage = data.get("usage") or {}
    mapped = {"input_tokens": usage.get("prompt_tokens", 0), "output_tokens": usage.get("completion_tokens", 0)}
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    if cached:
        mapped["cache_read_input_tokens"] = cached
    return Reply(content=blocks, stop_reason=stop, usage=mapped, latency_ms=latency_ms)


def _text_of(content) -> str:
    if isinstance(content, list):  # some providers return content as typed chunks
        return " ".join(part.get("text", "") for part in content if part.get("type") == "text")
    return content or ""


def _strip_thinking(text: str) -> str:
    """Some open models write their reasoning inline as <think>...</think>; never speak it."""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


def _retry_after(response: httpx.Response, default: float) -> float:
    try:
        return float(response.headers.get("retry-after", default))
    except ValueError:
        return default


PROVIDERS = {"anthropic": AnthropicLLM, "openai_compatible": OpenAICompatibleLLM}


def build_llm(settings: LLMSettings) -> LLM:
    return PROVIDERS[settings.provider](settings)
