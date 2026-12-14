"""The browser console: a whole call over its HTTP API with a scripted model, including the
secure keypad, plus the event-stream framing and the gateway's CORS rule for the keypad."""

import asyncio
import json
import queue
import time

from fastapi.testclient import TestClient

from agent.voice import VoiceError
from agent.webapp import _stream, create_app
from payments.app import create_app as create_payments_app
from tests.fakes import calls, says
from tests.helpers import day


class DepositCall:
    """Books the suite, then takes the deposit once the caller agrees."""

    def __init__(self):
        self.step, self.held = 0, None

    def check(self):
        pass

    def complete(self, *, system, messages, tools):
        self.step += 1
        last = messages[-1]["content"]
        result = json.loads(last[0]["content"]) if isinstance(last, list) else {}
        if self.step == 1:
            return calls("create_booking", room_type="SUITE", check_in=day(7).isoformat(),
                         check_out=day(9).isoformat(), adults=2, first_name="Ana", last_name="Lima")  # fmt: skip
        if self.step == 2:
            self.held = result
            return says(f"It's held for you. The deposit is {result['deposit']}. Shall I take it now?")
        if self.step == 3:
            return calls("collect_deposit", text="I'll open the secure keypad.", tool_id="t2",
                         confirmation_number=self.held["confirmation_number"], amount=self.held["deposit"])  # fmt: skip
        return says(f"All set, paid with the {result['card']}.")


def console(env, monkeypatch, tmp_path, llm, voice=None):
    monkeypatch.chdir(tmp_path)  # no .env here, and call logs land in tmp_path/var
    app = create_app(connect=lambda services: (env.pms_client, env.payments_client), make_llm=lambda s: llm,
                     make_voice=lambda settings: voice, check_model=False)  # fmt: skip
    return TestClient(app), app


class FakeVoice:
    def __init__(self, fail=None):
        self.made, self.fail = [], fail

    def synthesize(self, text):
        if self.fail:
            raise VoiceError(self.fail)
        self.made.append(text)
        return b"mp3:" + text.encode()


def events_until(call, kind, timeout=10.0):
    seen, deadline = [], time.monotonic() + timeout
    while True:
        event = call.events.get(timeout=max(0.01, deadline - time.monotonic()))
        seen.append(event)
        if event["type"] == kind:
            return seen


def test_a_call_with_a_deposit_through_the_console(env, monkeypatch, tmp_path):
    client, app = console(env, monkeypatch, tmp_path, DepositCall())
    assert "The Juniper House" in client.get("/").text
    started = client.post("/api/calls").json()
    call_id, call = started["call_id"], app.state.calls[started["call_id"]]
    assert started["payments_url"] == env.config.services.payments_url
    assert [e["type"] for e in events_until(call, "ready")] == ["busy", "agent", "ready"]  # the greeting

    client.post(f"/api/calls/{call_id}/say", json={"text": "Book the suite please, two adults"})
    booked = events_until(call, "ready")
    assert any(e["type"] == "tool" and e["tool"] == "create_booking" for e in booked)
    assert client.post(f"/api/calls/{call_id}/card", json={"cancel": True}).status_code == 409  # no keypad yet

    client.post(f"/api/calls/{call_id}/say", json={"text": "Yes, take it", "confidence": 0.92})
    assert events_until(call, "keypad")[-1]["amount"] == "$435.68"
    token = env.payments_client.tokenize("4242 4242 4242 4242", 12, 2030, "123")  # the page does this itself
    card = {"token": token["id"], "brand": token["brand"], "last4": token["last4"]}
    assert client.post(f"/api/calls/{call_id}/card", json=card).status_code == 202
    paid = events_until(call, "ready")
    assert [e["text"] for e in paid if e["type"] == "agent"][-1] == "All set, paid with the Visa ending 4242."

    client.post(f"/api/calls/{call_id}/hangup")
    assert events_until(call, "ended")[-1]["reason"] == "caller hung up"


def test_june_speaks_with_the_servers_voice_when_one_is_configured(env, monkeypatch, tmp_path):
    voice = FakeVoice()
    client, _ = console(env, monkeypatch, tmp_path, DepositCall(), voice=voice)
    assert client.post("/api/calls").json()["voice"] == "server"
    for _ in range(2):
        spoken = client.post("/api/speech", json={"text": "Thank you for calling."})
        assert spoken.headers["content-type"] == "audio/mpeg" and spoken.content == b"mp3:Thank you for calling."
    assert voice.made == ["Thank you for calling."]  # a repeated line, like the greeting, is made once


def test_without_a_server_voice_the_page_uses_the_browsers(env, monkeypatch, tmp_path):
    client, _ = console(env, monkeypatch, tmp_path, DepositCall())
    assert client.post("/api/calls").json()["voice"] == "browser"
    assert client.post("/api/speech", json={"text": "Hello."}).status_code == 404


def test_a_failing_voice_says_why_so_the_page_can_switch_to_the_browsers(env, monkeypatch, tmp_path):
    client, _ = console(
        env, monkeypatch, tmp_path, DepositCall(), voice=FakeVoice(fail="the Cartesia account is out of credits")
    )
    answer = client.post("/api/speech", json={"text": "Hello."})
    assert answer.status_code == 502 and answer.json()["detail"] == "the Cartesia account is out of credits"


def test_events_stream_as_server_sent_events_until_the_call_ends():
    class FakeCall:
        events = queue.Queue()

    for event in ({"type": "agent", "text": "Hello"}, {"type": "ended", "reason": "caller hung up"}):
        FakeCall.events.put(event)

    async def collect():
        return [chunk async for chunk in _stream(FakeCall())]

    assert asyncio.run(collect()) == [
        'data: {"type": "agent", "text": "Hello"}\n\n',
        'data: {"type": "ended", "reason": "caller hung up"}\n\n',
    ]


def test_only_local_pages_may_send_cards_to_the_gateway(gateway):
    client = TestClient(create_payments_app(gateway))
    preflight = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}
    local = client.options("/v1/tokens", headers={"Origin": "http://localhost:8000", **preflight})
    assert local.headers.get("access-control-allow-origin") == "http://localhost:8000"
    elsewhere = client.options("/v1/tokens", headers={"Origin": "https://example.com", **preflight})
    assert "access-control-allow-origin" not in elsewhere.headers
