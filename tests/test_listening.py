"""Listening on the server side: the short-lived Deepgram token the page connects with, the stream's
settings, and when the page falls back to Chrome's own recognizer."""

import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from pydantic import ValidationError

from agent.config import ListeningSettings
from agent.listening import DEEPGRAM_STREAM_URL, DeepgramListening, ListeningError, build_listening

SETTINGS = ListeningSettings(provider="deepgram", api_key_env="TEST_DEEPGRAM_KEY", model="nova-3", endpointing_ms=300)


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setenv("TEST_DEEPGRAM_KEY", "dg-test-key")


def deepgram(answer):
    return httpx.MockTransport(answer)


def test_the_page_gets_a_short_lived_token_minted_with_the_key(key):
    sent = []

    def answer(request):
        sent.append(request)
        return httpx.Response(200, json={"access_token": "jwt-for-the-page", "expires_in": 60})

    settings = DeepgramListening(SETTINGS, transport=deepgram(answer)).stream_settings()
    request = sent[0]
    assert request.method == "POST" and request.url == "https://api.deepgram.com/v1/auth/grant"
    assert request.headers["Authorization"] == "Token dg-test-key"
    assert json.loads(request.content) == {"ttl_seconds": 60}
    assert settings["token"] == "jwt-for-the-page" and "dg-test-key" not in json.dumps(settings)


def test_the_stream_asks_for_partial_words_speech_events_and_the_configured_pauses(key):
    url = DeepgramListening(SETTINGS, transport=deepgram(lambda r: httpx.Response(200))).stream_url()
    assert url.startswith(DEEPGRAM_STREAM_URL)
    params = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert params["model"] == "nova-3" and params["interim_results"] == "true" and params["vad_events"] == "true"
    assert params["endpointing"] == "300" and params["utterance_end_ms"] == "1000"
    assert "encoding" not in params  # the page sends WebM/Opus, which carries its own header


@pytest.mark.parametrize(("status", "reason"), [(401, "turned down the key"), (500, "answered 500")])
def test_deepgram_errors_become_plain_reasons(key, status, reason):
    listening = DeepgramListening(SETTINGS, transport=deepgram(lambda r: httpx.Response(status, text="no")))
    with pytest.raises(ListeningError, match=reason):
        listening.access_token()


def test_the_page_uses_chromes_recognizer_without_a_key_or_with_the_browser_provider(monkeypatch):
    monkeypatch.delenv("TEST_DEEPGRAM_KEY", raising=False)
    assert build_listening(SETTINGS) is None
    monkeypatch.setenv("TEST_DEEPGRAM_KEY", "dg-test-key")
    assert build_listening(SETTINGS.model_copy(update={"provider": "browser"})) is None
    assert isinstance(build_listening(SETTINGS), DeepgramListening)


def test_deepgram_listening_needs_a_key_variable_and_a_model():
    with pytest.raises(ValidationError):
        ListeningSettings(provider="deepgram")
    assert ListeningSettings(provider="browser").barge_in is True
