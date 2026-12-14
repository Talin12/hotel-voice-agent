"""A minimal web console for the phone agent: place a call to the hotel from the browser.

    uvicorn agent.webapp:create_app --factory --port 8000   (`make up` starts it with the PMS and gateway)

Each call runs the same engine as the terminal (engine.py) on its own worker thread. The page sends
caller turns over HTTP and receives everything else as server-sent events: June's lines, the tools
she used, operator notes, the secure keypad, transfers. Card details never reach this server: the
page sends them straight to the payment gateway and passes on only the token it gets back.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import threading
import traceback
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from .channel import CapturedCard
from .cli import _load_dotenv
from .clients import connect_services
from .config import PropertyConfig, load_property
from .engine import Agent
from .handoff import Handoff
from .kb import KnowledgeBase
from .listening import ListeningError, build_listening
from .llm import LLMError, build_llm
from .prompt import render_system_prompt
from .session import CallSession
from .tools import Toolbox
from .voice import VoiceError, build_voice

INDEX_PAGE = Path(__file__).parent / "static" / "index.html"
KEYPAD_TIMEOUT_SECONDS = 300
CALLER_ID = "+1 707 555 0199"


class SayRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    confidence: float | None = Field(default=None, ge=0, le=1, description="The speech recognizer's score.")
    # Set when the caller talked over June: what she got out before stopping, and what was never heard.
    heard: str | None = Field(default=None, max_length=2000)
    unheard: str | None = Field(default=None, max_length=4000)


class SpeechRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1500)


class CardRequest(BaseModel):
    token: str | None = None  # from the gateway's /v1/tokens, never a card number
    brand: str | None = None
    last4: str | None = Field(default=None, pattern=r"^\d{4}$")
    cancel: bool = False


class WebChannel:
    """The phone line, as seen by the engine: everything it does becomes an event for the page."""

    def __init__(self, call: CallRunner) -> None:
        self.call = call

    def say(self, text: str) -> None:
        self.call.emit("agent", text=text)

    def stream_line(self) -> _LineEvents:
        """A line sent to the page sentence by sentence while the model writes it."""
        self.call.lines += 1
        return _LineEvents(self.call, self.call.lines)

    def show(self, event: str) -> None:
        pass  # the page renders structured session events instead of the terminal's trace lines

    def transfer(self, department: str, number: str, summary: str) -> None:
        self.call.emit("transfer", department=department, number=number, summary=summary)

    def capture_card(self, amount: str) -> CapturedCard | None:
        self.call.emit("keypad", amount=amount)
        try:
            card = self.call.cards.get(timeout=KEYPAD_TIMEOUT_SECONDS)
        except queue.Empty:
            card = None
        self.call.emit("keypad_closed")
        return card


class _LineEvents:
    def __init__(self, call: CallRunner, line: int) -> None:
        self.call, self.line, self.sent = call, line, False

    def send(self, text: str) -> None:
        self.call.emit("agent_part", line=self.line, text=text)
        self.sent = True

    def close(self) -> None:
        if self.sent:  # a reply with no text (only a tool call) sends nothing at all
            self.call.emit("agent_end", line=self.line)


class CallRunner:
    """One call: the engine on a worker thread, fed caller turns from an inbox, emitting events."""

    def __init__(
        self,
        config: PropertyConfig,
        kb: KnowledgeBase,
        static_prompt: str,
        connect: Callable,
        make_llm: Callable,
    ) -> None:
        self.events: queue.Queue[dict] = queue.Queue()
        self.inbox: queue.Queue[tuple] = queue.Queue()
        self.cards: queue.Queue[CapturedCard | None] = queue.Queue(maxsize=1)
        self.keypad_open = False
        self.lines = 0  # streamed lines so far, so the page can tell them apart
        pms, payments = connect(config.services)
        self.session = CallSession.start(caller_number=CALLER_ID, log_dir=Path("var/calls"))
        self.session.listener = self._on_session_event
        channel = WebChannel(self)
        handoff = Handoff(config, channel, tickets_path=Path("var/tickets.jsonl"))
        toolbox = Toolbox(
            config=config, kb=kb, pms=pms, payments=payments, channel=channel, handoff=handoff, session=self.session
        )
        self.agent = Agent(
            config=config, llm=make_llm(config.llm), toolbox=toolbox, session=self.session, channel=channel,
            handoff=handoff, static_prompt=static_prompt,
        )  # fmt: skip
        threading.Thread(target=self._run, name=self.session.call_id, daemon=True).start()

    def emit(self, kind: str, **data) -> None:
        if kind == "keypad":
            self.keypad_open = True
        elif kind == "keypad_closed":
            self.keypad_open = False
        self.events.put({"type": kind, **data})

    def submit_card(self, card: CapturedCard | None) -> None:
        self.cards.put_nowait(card)

    def _run(self) -> None:
        self.emit("busy")
        self.agent.greet()
        self.emit("ready")
        while not self.session.ended:
            kind, *args = self.inbox.get()
            if kind == "hangup":
                self.session.end("caller hung up")
                break
            self.emit("busy")
            try:
                if kind == "say":
                    self.agent.caller_said(*args)
                elif kind == "silence":
                    self.agent.caller_silent()
            except Exception:  # never leave the page waiting on a crashed turn
                self.session.log("turn_crashed", traceback=traceback.format_exc())
                self.emit("note", text="Something went wrong on our side during that turn.")
            self.emit("ready")

    def _on_session_event(self, entry: dict) -> None:
        event = entry["event"]
        if event == "tool_call":
            self.emit("tool", tool=entry["tool"], input=entry["input"], result=entry["result"], ms=entry["ms"])
        elif event == "llm_reply":
            usage = entry.get("usage") or {}
            self.emit(
                "model",
                ms=entry["ms"],
                first_ms=entry.get("first_text_ms"),
                cached=usage.get("cache_read_input_tokens", 0),
            )
        elif event == "operator_note":
            self.emit("note", text=f"Phone system note to June: {entry['text']}")
        elif event == "automatic_handoff":
            self.emit("note", text=f"Automatic hand-off ({entry['reason']}): the engine passes the call to staff.")
        elif event == "ticket_created":
            self.emit("note", text=f"Message left for staff (ticket {entry['ticket']}).")
        elif event == "call_ended":
            self.emit("ended", reason=entry["reason"])


def create_app(
    property_id: str = "juniper-house",
    *,
    connect: Callable = connect_services,
    make_llm: Callable = build_llm,
    make_voice: Callable = build_voice,
    make_listening: Callable = build_listening,
    check_model: bool = True,
) -> FastAPI:
    _load_dotenv(Path(".env"))
    config = load_property(property_id, llm_profile=os.environ.get("LLM_PROFILE"))
    kb = KnowledgeBase.load(config.kb_dir)
    static_prompt = render_system_prompt(config, kb)
    calls: dict[str, CallRunner] = {}
    model_ok = {"checked": not check_model}
    voice = make_voice(config.voice)  # None: the page speaks with the browser's own voices
    listening = make_listening(config.listening)  # None: the page listens with the browser's own recognizer

    app = FastAPI(title=f"{config.property.name}: phone console", docs_url=None, redoc_url=None)
    app.state.calls = calls  # for tests and debugging

    def find(call_id: str) -> CallRunner:
        if call_id not in calls:
            raise HTTPException(404, "No such call.")
        return calls[call_id]

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(INDEX_PAGE, headers={"Cache-Control": "no-cache"})  # always check for a newer page

    @app.post("/api/calls", status_code=201)
    def start_call() -> dict:
        if not model_ok["checked"]:
            try:
                make_llm(config.llm).check()
            except LLMError as exc:
                raise HTTPException(503, f"June's model ({config.llm.profile}) can't be reached: {exc}") from exc
            model_ok["checked"] = True
        call = CallRunner(config, kb, static_prompt, connect, make_llm)
        calls[call.session.call_id] = call
        return {
            "call_id": call.session.call_id,
            "hotel": config.property.name,
            "agent": config.agent.name,
            "model": config.llm.model,
            "caller_id": CALLER_ID,
            "payments_url": config.services.payments_url,
            "unclear_below": config.speech.low_confidence_below,
            "voice": "server" if voice else "browser",
            "listening": {
                "mode": "stream" if listening else "browser",
                "barge_in": config.listening.barge_in,
                "backchannels": config.listening.backchannels,
                "silence_seconds": config.listening.silence_seconds,
            },
        }

    @app.get("/api/calls/{call_id}/media")
    def media(call_id: str) -> dict:
        """Short-lived tokens for the page's own speech and listening streams, minted side by side."""
        find(call_id)
        problems: list[str] = []

        def mint(source, label: str) -> dict | None:
            if source is None:
                return None
            try:
                return source.stream_settings()
            except (VoiceError, ListeningError) as exc:
                problems.append(f"{label}: {exc}")
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            tts = pool.submit(mint, voice, "June's voice")
            stt = pool.submit(mint, listening, "listening")
            return {"tts": tts.result(), "stt": stt.result(), "problems": problems}

    @lru_cache(maxsize=256)
    def spoken(text: str) -> bytes:
        return voice.synthesize(text)  # the greeting and other repeated lines are made once

    @app.post("/api/speech")
    def speech(body: SpeechRequest) -> Response:
        """One of June's lines as MP3, from the configured voice provider."""
        if voice is None:
            raise HTTPException(404, "No server voice is configured; the page uses the browser's voices.")
        try:
            return Response(content=spoken(body.text), media_type="audio/mpeg")
        except VoiceError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.get("/api/calls/{call_id}/events")
    async def events(call_id: str) -> StreamingResponse:
        return StreamingResponse(
            _stream(find(call_id)), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
        )

    @app.post("/api/calls/{call_id}/say", status_code=202)
    def say(call_id: str, body: SayRequest) -> dict:
        find(call_id).inbox.put(("say", body.text.strip(), body.confidence, body.heard, body.unheard))
        return {"queued": True}

    @app.post("/api/calls/{call_id}/silence", status_code=202)
    def silence(call_id: str) -> dict:
        find(call_id).inbox.put(("silence",))
        return {"queued": True}

    @app.post("/api/calls/{call_id}/card", status_code=202)
    def card(call_id: str, body: CardRequest) -> dict:
        call = find(call_id)
        if not call.keypad_open:
            raise HTTPException(409, "The keypad isn't open.")
        if body.cancel or not body.token:
            call.submit_card(None)
        else:
            call.submit_card(CapturedCard(token=body.token, brand=body.brand or "card", last4=body.last4 or ""))
        return {"accepted": True}

    @app.post("/api/calls/{call_id}/hangup", status_code=202)
    def hangup(call_id: str) -> dict:
        call = find(call_id)
        if call.keypad_open:
            call.submit_card(None)
        call.inbox.put(("hangup",))
        return {"queued": True}

    return app


async def _stream(call: CallRunner) -> AsyncIterator[str]:
    while True:
        try:
            event = await asyncio.to_thread(call.events.get, True, 15)
        except queue.Empty:
            yield ": still here\n\n"  # keeps proxies and the browser from closing an idle stream
            continue
        yield f"data: {json.dumps(event, default=str)}\n\n"
        if event["type"] == "ended":
            return
