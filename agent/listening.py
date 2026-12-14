"""How the browser console hears the caller: Deepgram's streaming speech recognition.

The page streams the caller's microphone (echo-cancelled by the browser, so June's own voice is
mostly removed) straight to Deepgram for the whole call, and gets back partial transcripts as the
caller speaks, a "speech started" event, and end-of-phrase markers. That is what lets the line stay
open and lets the caller cut June off by talking. The page connects with a short-lived token minted
here, so the API key never leaves .env. Without a key, or with `listening.provider: browser`,
build_listening returns None and the page falls back to Chrome's built-in recognizer.
"""

from __future__ import annotations

import os
from urllib.parse import urlencode

import httpx

from .config import ListeningSettings

DEEPGRAM_URL = "https://api.deepgram.com"
DEEPGRAM_STREAM_URL = "wss://api.deepgram.com/v1/listen"
TOKEN_SECONDS = 60  # only checked when the page opens the stream, which then stays open for the call


class ListeningError(Exception):
    pass


class DeepgramListening:
    def __init__(self, settings: ListeningSettings, transport: httpx.BaseTransport | None = None) -> None:
        key = os.environ.get(settings.api_key_env or "", "")
        if not key:
            raise ListeningError(f"set {settings.api_key_env} in .env to use Deepgram")
        self.settings = settings
        self.http = httpx.Client(
            base_url=DEEPGRAM_URL, headers={"Authorization": f"Token {key}"}, timeout=10, transport=transport
        )

    def access_token(self, seconds: int = TOKEN_SECONDS) -> str:
        """A short-lived token that can open a transcription stream and nothing else."""
        try:
            response = self.http.post("/v1/auth/grant", json={"ttl_seconds": seconds})
        except httpx.HTTPError as exc:
            raise ListeningError(f"can't reach Deepgram ({exc.__class__.__name__})") from exc
        if response.status_code in (401, 403):
            raise ListeningError(f"Deepgram turned down the key in {self.settings.api_key_env}")
        if response.status_code >= 400:
            raise ListeningError(f"Deepgram answered {response.status_code}: {response.text[:200]}")
        return response.json()["access_token"]

    def stream_url(self) -> str:
        params = {
            "model": self.settings.model,
            "language": self.settings.language,
            "interim_results": "true",  # words as they're spoken: needed to notice a caller cutting in
            "smart_format": "true",  # numbers and dates written the way the model expects them
            "endpointing": self.settings.endpointing_ms,
            "utterance_end_ms": self.settings.utterance_end_ms,
            "vad_events": "true",  # "speech started", the earliest sign the caller is talking
        }
        # No encoding or sample rate: the page sends WebM/Opus from MediaRecorder, which carries its own header.
        return f"{DEEPGRAM_STREAM_URL}?{urlencode(params)}"

    def stream_settings(self) -> dict:
        """What the page needs to open its own transcription stream for one call."""
        return {"provider": "deepgram", "url": self.stream_url(), "token": self.access_token()}


def build_listening(settings: ListeningSettings) -> DeepgramListening | None:
    """The streaming recognizer, or None when the page should use the browser's own."""
    if settings.provider != "deepgram":
        return None
    try:
        return DeepgramListening(settings)
    except ListeningError:
        return None
