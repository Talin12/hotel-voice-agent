"""The Claude adapter, run through the real Anthropic SDK against a mock HTTP transport.

No API key or network: the transport inspects the request the SDK actually sends and returns a
canned API response, so this checks our request shape and our parsing of the response.
"""

import json

import anthropic
import httpx2
import pytest

from agent.config import load_property
from agent.llm import AnthropicLLM, LLMError

RESPONSE = {
    "id": "msg_01",
    "type": "message",
    "role": "assistant",
    "model": "claude-haiku-5-5",
    "content": [
        {"type": "thinking", "thinking": "", "signature": "sig-abc"},
        {"type": "text", "text": "Let me check that."},
        {"type": "tool_use", "id": "toolu_01", "name": "lookup_hotel_info", "input": {"section_ids": ["pets"]}},
    ],
    "stop_reason": "tool_use",
    "stop_sequence": None,
    "usage": {
        "input_tokens": 40,
        "output_tokens": 25,
        "cache_read_input_tokens": 3100,
        "cache_creation_input_tokens": 0,
    },
}


def adapter(handler):
    settings = load_property("juniper-house").llm
    client = anthropic.Anthropic(
        api_key="test-key",
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    return AnthropicLLM(settings, client=client)


def request_args():
    system = [
        {"type": "text", "text": "static prompt", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "# This call"},
    ]
    messages = [
        {"role": "user", "content": "i need a room for the uh [inaudible]"},
        {"role": "system", "content": "The caller's last turn was transcribed with low confidence (0.35)."},
    ]
    tools = [{"name": "lookup_hotel_info", "description": "d", "input_schema": {"type": "object", "properties": {}}}]
    return {"system": system, "messages": messages, "tools": tools}


def test_the_request_carries_caching_effort_and_the_operator_note():
    sent = {}

    def handler(request):
        sent["path"] = request.url.path
        sent["body"] = json.loads(request.content)
        return httpx2.Response(200, json=RESPONSE)

    reply = adapter(handler).complete(**request_args())

    body = sent["body"]
    assert sent["path"] == "/v1/messages"
    assert body["model"] == "claude-haiku-5-5" and body["output_config"] == {"effort": "medium"}
    assert body["cache_control"] == {"type": "ephemeral"}  # automatic caching of the conversation
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}  # explicit breakpoint after the static prompt
    assert body["messages"][1] == {"role": "system", "content": request_args()["messages"][1]["content"]}
    assert not {"temperature", "top_p", "top_k", "thinking"} & set(body)  # adaptive thinking is the default

    assert reply.text == "Let me check that."
    assert reply.tool_calls == [RESPONSE["content"][2]]
    assert reply.content[0] == {"type": "thinking", "thinking": "", "signature": "sig-abc"}  # kept for replay
    assert reply.stop_reason == "tool_use" and reply.usage["cache_read_input_tokens"] == 3100


@pytest.mark.parametrize(
    ("status", "kind"),
    [(401, "auth"), (429, "rate_limited"), (400, "bad_request"), (529, "api_error")],
)
def test_api_failures_become_llm_errors(status, kind):
    def handler(request):
        error = {"type": "error", "error": {"type": "api_error", "message": "nope"}}
        return httpx2.Response(status, json=error)

    with pytest.raises(LLMError) as raised:
        adapter(handler).complete(**request_args())
    assert raised.value.kind == kind


def test_missing_credentials_become_a_clear_error(monkeypatch, tmp_path):
    for variable in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path))  # and no `ant auth login` profile either
    with pytest.raises(LLMError) as raised:
        AnthropicLLM(load_property("juniper-house").llm).check()
    assert raised.value.kind == "auth"
