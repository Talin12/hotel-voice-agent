"""June's voice on the server: what goes to Cartesia, how its answers are read, and when the page
falls back to the browser's own voices."""

import json

import httpx
import pytest
from pydantic import ValidationError

from agent.config import VoiceSettings
from agent.voice import CARTESIA_VERSION, CartesiaVoice, VoiceError, build_voice

SETTINGS = VoiceSettings(provider="cartesia", api_key_env="TEST_CARTESIA_KEY", model="sonic-3.6", voice_id="v-june")


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setenv("TEST_CARTESIA_KEY", "sk_car_test")


def cartesia(answer):
    return httpx.MockTransport(answer)


def test_a_line_goes_out_with_the_key_api_version_model_and_voice(key):
    sent = []

    def answer(request):
        sent.append(request)
        return httpx.Response(200, content=b"mp3 bytes", headers={"Content-Type": "audio/mpeg"})

    assert CartesiaVoice(SETTINGS, transport=cartesia(answer)).synthesize("Thank you for calling.") == b"mp3 bytes"
    request = sent[0]
    assert request.method == "POST" and request.url == "https://api.cartesia.ai/tts/bytes"
    assert request.headers["Authorization"] == "Bearer sk_car_test"
    assert request.headers["Cartesia-Version"] == CARTESIA_VERSION
    body = json.loads(request.content)
    assert body["model_id"] == "sonic-3.6" and body["transcript"] == "Thank you for calling."
    assert body["voice"] == {"id": "v-june"} and body["language"] == "en"
    assert body["output_format"] == {"container": "mp3", "sample_rate": 44100, "bit_rate": 128000}
    assert "generation_config" not in body  # normal speed needs nothing extra


def test_the_page_streams_with_a_short_lived_token_not_the_key(key):
    sent = []

    def answer(request):
        sent.append(request)
        return httpx.Response(200, json={"token": "page-token"})

    settings = CartesiaVoice(SETTINGS, transport=cartesia(answer)).stream_settings()
    request = sent[0]
    assert request.method == "POST" and request.url == "https://api.cartesia.ai/access-token"
    assert json.loads(request.content) == {"grants": {"tts": True}, "expires_in": 900}
    assert settings == {
        "provider": "cartesia", "url": "wss://api.cartesia.ai/tts/websocket", "version": CARTESIA_VERSION,
        "token": "page-token", "model": "sonic-3.6", "voice": "v-june", "language": "en", "speed": 1.0,
    }  # fmt: skip
    assert "sk_car_test" not in json.dumps(settings)


def test_with_no_voice_configured_one_is_picked_from_the_library_once(key):
    sent = []

    def answer(request):
        sent.append(request)
        if request.url.path == "/voices":
            found = request.url.params.get("q") == "customer support"
            return httpx.Response(200, json={"data": [{"id": "v-support", "status": "active"}] if found else []})
        return httpx.Response(200, content=b"mp3")

    voice = CartesiaVoice(SETTINGS.model_copy(update={"voice_id": None}), transport=cartesia(answer))
    voice.synthesize("One.")
    voice.synthesize("Two.")
    searches = [r for r in sent if r.url.path == "/voices"]
    assert len(searches) == 1 and searches[0].url.params["gender"] == "feminine"
    assert [json.loads(r.content)["voice"]["id"] for r in sent if r.url.path == "/tts/bytes"] == ["v-support"] * 2


@pytest.mark.parametrize(
    ("status", "reason"),
    [(401, "turned down the key in TEST_CARTESIA_KEY"), (402, "out of credits"), (500, "answered 500")],
)
def test_cartesia_errors_become_plain_reasons(key, status, reason):
    voice = CartesiaVoice(SETTINGS, transport=cartesia(lambda request: httpx.Response(status, text="no")))
    with pytest.raises(VoiceError, match=reason):
        voice.synthesize("Hello.")


def test_an_unreachable_cartesia_is_a_voice_error(key):
    def answer(request):
        raise httpx.ConnectError("no route")

    with pytest.raises(VoiceError, match="can't reach Cartesia"):
        CartesiaVoice(SETTINGS, transport=cartesia(answer)).synthesize("Hello.")


def test_the_page_uses_chromes_voices_without_a_key_or_with_the_browser_provider(monkeypatch):
    monkeypatch.delenv("TEST_CARTESIA_KEY", raising=False)
    assert build_voice(SETTINGS) is None
    monkeypatch.setenv("TEST_CARTESIA_KEY", "sk_car_test")
    assert build_voice(SETTINGS.model_copy(update={"provider": "browser"})) is None
    assert isinstance(build_voice(SETTINGS), CartesiaVoice)


def test_a_cartesia_voice_needs_a_key_variable_and_a_model():
    with pytest.raises(ValidationError):
        VoiceSettings(provider="cartesia")
    assert VoiceSettings(provider="browser").voice_id is None
