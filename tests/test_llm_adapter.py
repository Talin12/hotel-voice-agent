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
    settings = load_property("juniper-house").llm
    assert body["model"] == "claude-haiku-5-5" and body["output_config"] == {"effort": settings.effort}
    assert body["cache_control"] == {"type": "ephemeral"}  # automatic caching of the conversation
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}  # explicit breakpoint after the static prompt
    assert body["messages"][1] == {"role": "system", "content": request_args()["messages"][1]["content"]}
    assert not {"temperature", "top_p", "top_k"} & set(body)  # the model rejects sampling parameters
    thinking = load_property("juniper-house").llm.thinking  # adaptive is the API's default, so it isn't sent
    assert body.get("thinking") == ({"type": "disabled"} if thinking == "disabled" else None)

    assert reply.text == "Let me check that."
    assert reply.tool_calls == [RESPONSE["content"][2]]
    assert reply.content[0] == {"type": "thinking", "thinking": "", "signature": "sig-abc"}  # kept for replay
    assert reply.stop_reason == "tool_use" and reply.usage["cache_read_input_tokens"] == 3100


def sse(*events: dict) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


STREAM = sse(
    {"type": "message_start", "message": {**RESPONSE, "content": [], "stop_reason": None,
                                          "usage": {"input_tokens": 40, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig-abc"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Let me "}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "check that."}},
    {"type": "content_block_stop", "index": 1},
    {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_01",
                                                                  "name": "lookup_hotel_info", "input": {}}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta",
                                                          "partial_json": '{"section_ids": ["pets"]}'}},
    {"type": "content_block_stop", "index": 2},
    {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
     "usage": {"output_tokens": 25}},
    {"type": "message_stop"},
)  # fmt: skip


def test_a_streamed_reply_hands_over_its_text_as_it_arrives_and_ends_as_the_same_reply():
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx2.Response(200, content=STREAM, headers={"content-type": "text/event-stream"})

    pieces = []
    reply = adapter(handler).complete(**request_args(), on_text=pieces.append)
    assert sent[0]["stream"] is True and sent[0]["cache_control"] == {"type": "ephemeral"}
    assert pieces == ["Let me ", "check that."]
    assert reply.text == "Let me check that." and reply.stop_reason == "tool_use"
    assert reply.tool_calls == [{"type": "tool_use", "id": "toolu_01", "name": "lookup_hotel_info",
                                 "input": {"section_ids": ["pets"]}}]  # fmt: skip
    assert reply.content[0] == {"type": "thinking", "thinking": "", "signature": "sig-abc"}  # replayed unchanged
    assert reply.first_text_ms is not None


def test_thinking_can_be_switched_off_in_the_config():
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx2.Response(200, json=RESPONSE)

    llm = adapter(handler)
    llm.settings = llm.settings.model_copy(update={"thinking": "disabled"})
    llm.complete(**request_args())
    llm.settings = llm.settings.model_copy(update={"thinking": "adaptive"})
    llm.complete(**request_args())
    assert sent[0]["thinking"] == {"type": "disabled"} and "thinking" not in sent[1]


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


# ---------------------------------------------------------------------- OpenAI-compatible providers

import httpx  # noqa: E402

from agent.llm import OpenAICompatibleLLM, from_chat_completion, to_chat_messages  # noqa: E402


def chat_adapter(handler, monkeypatch, sleeps=None):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    settings = load_property("juniper-house", llm_profile="mistral").llm
    http = httpx.Client(base_url=settings.base_url, transport=httpx.MockTransport(handler))
    return OpenAICompatibleLLM(settings, http=http, sleep=(sleeps.append if sleeps is not None else lambda s: None))


def test_the_conversation_translates_to_chat_completions():
    system = [{"type": "text", "text": "static"}, {"type": "text", "text": "# This call"}]
    messages = [
        {"role": "user", "content": "can I bring my dog"},
        {"role": "system", "content": "Low confidence transcript."},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "s"},
                {"type": "text", "text": "Let me check."},
                {"type": "tool_use", "id": "call1", "name": "lookup_hotel_info", "input": {"section_ids": ["pets"]}},
            ],
        },
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call1", "content": '{"sections": []}'}]},
    ]
    chat = to_chat_messages(system, messages)
    assert chat[0] == {"role": "system", "content": "static\n\n# This call"}
    assert chat[1]["role"] == "user" and chat[1]["content"].startswith("can I bring my dog\n\n[Phone system note")
    assert chat[2] == {
        "role": "assistant",
        "content": "Let me check.",
        "tool_calls": [
            {"id": "call1", "type": "function",
             "function": {"name": "lookup_hotel_info", "arguments": '{"section_ids": ["pets"]}'}}
        ],
    }  # fmt: skip
    assert chat[3] == {
        "role": "tool",
        "tool_call_id": "call1",
        "name": "lookup_hotel_info",
        "content": '{"sections": []}',
    }


def test_a_chat_completion_becomes_a_reply():
    function = {"name": "lookup_hotel_info", "arguments": '{"section_ids": ["pets"]}'}
    message = {
        "content": "<think>they want pets</think>Let me check.",
        "tool_calls": [{"id": "abc123xyz", "type": "function", "function": function}],
    }
    data = {
        "choices": [{"finish_reason": "tool_calls", "message": message}],
        "usage": {"prompt_tokens": 900, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 800}},
    }
    reply = from_chat_completion(data)
    assert reply.text == "Let me check."  # inline reasoning is never spoken
    assert reply.tool_calls == [
        {"type": "tool_use", "id": "abc123xyz", "name": "lookup_hotel_info", "input": {"section_ids": ["pets"]}}
    ]
    assert reply.stop_reason == "tool_use"
    assert reply.usage == {"input_tokens": 900, "output_tokens": 20, "cache_read_input_tokens": 800}


def test_rate_limits_are_retried_and_the_request_shape_is_right(monkeypatch):
    sent, sleeps = [], []

    def handler(request):
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            return httpx.Response(429, headers={"retry-after": "1.5"}, json={"message": "slow down"})
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "Hi!"}}]})

    tools = [{"name": "end_call", "description": "Hang up.", "input_schema": {"type": "object", "properties": {}}}]
    reply = chat_adapter(handler, monkeypatch, sleeps).complete(
        system=[{"type": "text", "text": "s"}], messages=[{"role": "user", "content": "hello"}], tools=tools
    )
    assert reply.text == "Hi!" and sleeps == [1.5]
    assert sent[1]["model"] == "mistral-small-latest"
    assert sent[1]["tools"] == [
        {
            "type": "function",
            "function": {"name": "end_call", "description": "Hang up.", "parameters": tools[0]["input_schema"]},
        }
    ]


def test_bad_credentials_and_missing_keys_are_clear(monkeypatch):
    with pytest.raises(LLMError) as raised:
        chat_adapter(lambda request: httpx.Response(401, json={"message": "Unauthorized"}), monkeypatch).check()
    assert raised.value.kind == "auth"

    monkeypatch.delenv("MISTRAL_API_KEY")
    with pytest.raises(LLMError) as raised:
        OpenAICompatibleLLM(load_property("juniper-house", llm_profile="mistral").llm)
    assert raised.value.kind == "auth" and "MISTRAL_API_KEY" in str(raised.value)


def test_the_engine_runs_a_tool_round_trip_through_the_chat_adapter(env, clock, monkeypatch):
    from agent.engine import Agent
    from agent.prompt import render_system_prompt

    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            arguments = '{"section_ids": ["parking"]}'
            call = {
                "id": "k3J9x2LpQ",
                "type": "function",
                "function": {"name": "lookup_hotel_info", "arguments": arguments},
            }
            choice = {"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [call]}}
        else:
            choice = {"finish_reason": "stop", "message": {"content": "Parking is $20 a night."}}
        return httpx.Response(200, json={"choices": [choice]})

    agent = Agent(
        config=env.config, llm=chat_adapter(handler, monkeypatch), toolbox=env.toolbox, session=env.session,
        channel=env.channel, handoff=env.handoff, static_prompt=render_system_prompt(env.config, env.kb), now=clock.now,
    )  # fmt: skip
    agent.caller_said("How much is parking?")
    assert env.channel.said == ["Parking is $20 a night."]
    tool_message = requests[1]["messages"][-1]
    assert tool_message["role"] == "tool" and tool_message["tool_call_id"] == "k3J9x2LpQ"
    assert "$20 per night" in tool_message["content"]
