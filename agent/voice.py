"""June's voice in the browser console: her lines turned into natural speech on the server.

The page posts each of June's lines to the console's server, which asks Cartesia's Sonic model for
an MP3 and passes it back, so the key never leaves .env. Without a key, or with
`voice.provider: browser` in property.yaml, build_voice returns None and the page reads June's
lines with Chrome's built-in voices instead.
"""

from __future__ import annotations

import os
import threading

import httpx

from .config import VoiceSettings

CARTESIA_URL = "https://api.cartesia.ai"
CARTESIA_VERSION = "2026-08-14"
# When property.yaml names no voice: the first match for these searches among feminine English voices.
VOICE_SEARCHES = ["customer support", "receptionist", "friendly", "warm"]


class VoiceError(Exception):
    pass


class CartesiaVoice:
    def __init__(self, settings: VoiceSettings, transport: httpx.BaseTransport | None = None) -> None:
        key = os.environ.get(settings.api_key_env or "", "")
        if not key:
            raise VoiceError(f"set {settings.api_key_env} in .env to use Cartesia's voices")
        self.settings = settings
        self.http = httpx.Client(
            base_url=CARTESIA_URL,
            headers={"Authorization": f"Bearer {key}", "Cartesia-Version": CARTESIA_VERSION},
            timeout=20,
            transport=transport,
        )
        self._voice_id = settings.voice_id
        self._lock = threading.Lock()

    @property
    def voice_id(self) -> str:
        """The voice in use; picked from Cartesia's library on first use when property.yaml names none."""
        with self._lock:
            if not self._voice_id:
                self._voice_id = self._pick_voice()
            return self._voice_id

    def synthesize(self, text: str) -> bytes:
        """The line as an MP3."""
        body = {
            "model_id": self.settings.model,
            "transcript": text,
            "voice": {"id": self.voice_id},
            "output_format": {"container": "mp3", "sample_rate": 44100, "bit_rate": 128000},
            "language": self.settings.language,
        }
        if self.settings.speed != 1.0:
            body["generation_config"] = {"speed": self.settings.speed}
        return self._send("POST", "/tts/bytes", json=body).content

    def voices(self, *, gender: str | None = "feminine", query: str | None = None) -> list[dict]:
        """Voices in Cartesia's library for the configured language (the first 100)."""
        params: dict = {"language": self.settings.language, "limit": 100}
        if gender:
            params["gender"] = gender
        if query:
            params["q"] = query
        return self._send("GET", "/voices", params=params).json().get("data", [])

    def _pick_voice(self) -> str:
        for query in [*VOICE_SEARCHES, None]:
            found = [v for v in self.voices(query=query) if v.get("status", "active") == "active"]
            if found:
                return found[0]["id"]
        raise VoiceError("Cartesia has no voices to choose from")

    def _send(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            response = self.http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise VoiceError(f"can't reach Cartesia ({exc.__class__.__name__})") from exc
        if response.status_code in (401, 403):
            raise VoiceError(f"Cartesia turned down the key in {self.settings.api_key_env}")
        if response.status_code == 402:
            raise VoiceError("the Cartesia account is out of credits")
        if response.status_code >= 400:
            raise VoiceError(f"Cartesia answered {response.status_code}: {response.text[:200]}")
        return response


def build_voice(settings: VoiceSettings) -> CartesiaVoice | None:
    """The server's voice, or None when the page should use the browser's own voices."""
    if settings.provider != "cartesia":
        return None
    try:
        return CartesiaVoice(settings)
    except VoiceError:
        return None
