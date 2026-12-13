"""One live voice call: VAD -> Whisper -> Claude -> sentence-streamed TTS, with barge-in."""

from __future__ import annotations

import asyncio
import logging
import re
import time

from ..brain.claude import BrainUnavailable
from ..security.permissions import ActionContext
from . import phrase_cache
from .engine import VoiceUnavailable
from .vad import EnergyVAD

log = logging.getLogger(__name__)

HANGUP = re.compile(r"\b(hang up|end (the )?call|goodbye|bye jarvis|that'?s all|that will be all)\b", re.I)
YES = re.compile(r"\b(yes|yeah|yep|confirm(ed)?|proceed|go ahead|do it|approved?|affirmative)\b", re.I)
NO = re.compile(r"\b(no|nope|cancel|stop|don'?t|negative|deny|abort)\b", re.I)
_MD = re.compile(r"[*_`#>\[\]]+|https?://\S+")


class SentenceSplitter:
    """Collects streamed text and emits speakable sentences as soon as they complete."""

    END = re.compile(r"([.!?…]+[\"')\]]*)(\s+|$)|\n+")

    def __init__(self, emit, min_len: int = 18):
        self.emit = emit
        self.min_len = min_len
        self.buf = ""

    def feed(self, text: str) -> None:
        self.buf += text
        while True:
            cut = None
            for m in self.END.finditer(self.buf):
                if m.group(0).startswith("\n") or (m.group(2) and m.end() >= self.min_len):
                    cut = m.end()
                    break
            if cut is None:
                return
            sentence, self.buf = self.buf[:cut], self.buf[cut:]
            self._out(sentence)

    def flush(self) -> None:
        if self.buf.strip():
            self._out(self.buf)
        self.buf = ""

    def _out(self, s: str) -> None:
        s = _MD.sub("", s).replace("\n", " ").strip()
        if s:
            self.emit(s)


class CallSession:
    def __init__(self, app, transport, call, ctx: ActionContext, mode: str = "vad", phone: bool = False):
        self.app = app
        self.t = transport
        self.call = call
        self.ctx = ctx
        self.ctx.meta["key"] = f"call:{call.id}"
        self.mode = mode  # "vad" (hands-free) or "ptt" (push-to-talk)
        self.phone = phone  # real phone line (8 kHz, no browser echo canceller)
        self.vad = EnergyVAD(silence_ms=int(app.config.get("voice.vad_silence_ms", 700)))
        self.state = ""
        self.audio_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=400)
        self._turn: asyncio.Task | None = None
        self._speak_q: asyncio.Queue[str | None] = asyncio.Queue()
        self._speaker: asyncio.Task | None = None
        self._speak_until = 0.0
        self._ptt_buf = bytearray()
        self._ptt_down = False
        self._closed = False
        self._bus_q = None
        self._engine_acquired = False

    # ----- plumbing ----------------------------------------------------
    async def set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            if self.phone:
                self.vad.boost = float(self.app.config.get("telephony.barge_in_boost", 2.5)) if state == "speaking" else 1.0
            await self.t.send_control({"type": "state", "state": state})
            self.app.bus.publish("call_state", call_id=self.call.id, state=state)

    def push_audio(self, pcm: bytes) -> None:
        if self.audio_q.full():
            try:
                self.audio_q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self.audio_q.put_nowait(pcm)

    async def handle_control(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "hangup":
            await self.close("user hung up")
        elif kind == "ptt":
            down = bool(msg.get("down"))
            if down and not self._ptt_down:
                self._ptt_buf.clear()
                await self._barge_in()
                await self.set_state("listening")
            elif not down and self._ptt_down and len(self._ptt_buf) > 16000 * 2 * 0.3:
                self._start_turn(bytes(self._ptt_buf))
            self._ptt_down = down
        elif kind == "text" and msg.get("text", "").strip():
            await self._barge_in()
            self._turn = asyncio.create_task(self._respond(msg["text"].strip()))

    # ----- lifecycle ---------------------------------------------------
    async def run(self) -> None:
        await self.t.send_control({"type": "audio_format", "in_rate": 16000, "out_rate": 24000})
        self._speaker = asyncio.create_task(self._speaker_loop())
        self._bus_q = self.app.bus.subscribe(maxsize=50)
        bus_task = asyncio.create_task(self._watch_bus())
        try:
            await self.set_state("connecting")
            self._say_cached("Establishing uplink, {title}.")
            try:
                await self.app.voice.acquire()
                self._engine_acquired = True
            except VoiceUnavailable as e:
                await self.t.send_control({"type": "error", "message": f"Voice engine unavailable: {e}"})
                await self.close("voice unavailable")
                return
            opening = self.call.briefing if self.call.direction == "outbound" else \
                phrase_cache.render("At your service, {title}.", self.app.config)
            self.say(opening)
            await self.t.send_control({"type": "transcript", "role": "jarvis", "text": opening})
            await self._audio_loop()
        finally:
            bus_task.cancel()
            if self._bus_q is not None:
                self.app.bus.unsubscribe(self._bus_q)
            await self.close("session ended")

    async def close(self, why: str = "") -> None:
        if self._closed:
            return
        self._closed = True
        for task in (self._turn, self._speaker):
            if task and not task.done():
                task.cancel()
        if not self.audio_q.full():
            self.audio_q.put_nowait(None)
        self.app.calls.end(self.call)
        if self._engine_acquired:
            self.app.voice.release()  # starts the idle-unload countdown
            self._engine_acquired = False
        try:
            await self.t.send_control({"type": "ended", "reason": why})
        except Exception:  # noqa: BLE001
            pass
        log.info("call %s closed: %s", self.call.id, why)

    async def _watch_bus(self) -> None:
        assert self._bus_q is not None
        while True:
            ev = await self._bus_q.get()
            if ev["type"] == "approval_request" and ev.get("key") == self.ctx.meta["key"]:
                if ev.get("can_approve_here", True):
                    self.say(f"Before I do that: {ev['summary']}. Shall I proceed, {self.app.config.get('user_title', 'sir')}?")
                else:
                    self.say("That action needs approval at the desktop console.")

    # ----- listening ---------------------------------------------------
    async def _audio_loop(self) -> None:
        last_level = 0.0
        while not self._closed:
            pcm = await self.audio_q.get()
            if pcm is None:
                return
            if self.mode == "ptt":
                if self._ptt_down:
                    self._ptt_buf.extend(pcm)
                    self.vad.feed(pcm)  # level only
                continue
            for ev in self.vad.feed(pcm):
                if ev[0] == "start":
                    if self._approval_pending():
                        continue
                    await self._barge_in()
                    await self.set_state("listening")
                elif ev[0] == "end":
                    self._start_turn(ev[1])
            now = time.monotonic()
            if now - last_level > 0.1:
                last_level = now
                await self.t.send_control({"type": "level", "mic": round(self.vad.level, 3)})
            if self.state == "speaking" and time.monotonic() > self._speak_until and self._speak_q.empty():
                await self.set_state("listening")

    def _approval_pending(self) -> bool:
        return self.app.broker.latest_for_key(self.ctx.meta["key"]) is not None

    def _start_turn(self, audio: bytes) -> None:
        if self._turn and not self._turn.done() and self._approval_pending():
            asyncio.create_task(self._approval_answer(audio))
            return
        if self._turn and not self._turn.done():
            self._turn.cancel()
        self._turn = asyncio.create_task(self._handle_utterance(audio))

    async def _approval_answer(self, audio: bytes) -> None:
        text = await self.app.voice.transcribe(audio)
        await self.t.send_control({"type": "transcript", "role": "user", "text": text})
        appr = self.app.broker.latest_for_key(self.ctx.meta["key"])
        if not appr:
            return
        if YES.search(text) and not NO.search(text):
            if not appr.can_approve_here:
                self.say("I'm afraid that has to be approved at the desktop console.")
                return
            self.app.broker.resolve(appr.id, True, can_approve_elevated=appr.can_approve_here)
            self._say_cached("Very good, {title}.")
        elif NO.search(text):
            self.app.broker.resolve(appr.id, False)
            self._say_cached("Understood. Cancelled.")
        else:
            self.say("Please say yes to proceed, or no to cancel.")

    async def _barge_in(self) -> None:
        busy = self.state in ("speaking", "processing") or not self._speak_q.empty()
        if self._turn and not self._turn.done() and not self._approval_pending():
            self._turn.cancel()
        while not self._speak_q.empty():
            self._speak_q.get_nowait()
        self._speak_until = 0.0
        if busy:
            await self.t.send_control({"type": "flush"})

    async def _handle_utterance(self, audio: bytes) -> None:
        await self.set_state("processing")
        try:
            text = await self.app.voice.transcribe(audio)
        except (VoiceUnavailable, RuntimeError, TimeoutError) as e:
            await self.t.send_control({"type": "error", "message": str(e)})
            await self.set_state("listening")
            return
        if not text:
            await self.set_state("listening")
            return
        await self.t.send_control({"type": "transcript", "role": "user", "text": text})
        if HANGUP.search(text) and len(text) < 60:
            self._say_cached("Ending the call. Goodbye, {title}.")
            await asyncio.sleep(2.5)
            await self.close("goodbye")
            return
        await self._respond(text)

    async def _respond(self, text: str) -> None:
        await self.set_state("processing")
        got_text = asyncio.Event()
        reply_parts: list[str] = []

        def emit(sentence: str) -> None:
            got_text.set()
            reply_parts.append(sentence)
            self.say(sentence)

        splitter = SentenceSplitter(emit)

        async def filler():
            try:
                await asyncio.wait_for(got_text.wait(), 3.0)
            except TimeoutError:
                self._say_cached("One moment, {title}.")

        filler_task = asyncio.create_task(filler())
        try:
            await self.app.brain.ask(f"call:{self.call.id}", text, self.ctx, on_text=splitter.feed,
                                     effort=self.app.config.get("voice_effort", "low"),
                                     extra_context=self.call.context or None)
            splitter.flush()
        except BrainUnavailable as e:
            emit(str(e))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("voice turn failed")
            emit(f"Something went wrong: {e}")
        finally:
            filler_task.cancel()
        if reply_parts:
            await self.t.send_control({"type": "transcript", "role": "jarvis", "text": " ".join(reply_parts)})

    # ----- speaking ----------------------------------------------------
    def say(self, text: str) -> None:
        self._speak_q.put_nowait(text)

    def _say_cached(self, template: str) -> None:
        self.say(phrase_cache.render(template, self.app.config))

    async def _speaker_loop(self) -> None:
        while True:
            text = await self._speak_q.get()
            if text is None:
                return
            try:
                pcm = await self._synth(text)
            except Exception as e:  # noqa: BLE001
                log.warning("tts failed: %s", e)
                continue
            if not pcm:
                continue
            await self.set_state("speaking")
            now = time.monotonic()
            self._speak_until = max(self._speak_until, now) + len(pcm) / 48000.0
            await self.t.send_audio(pcm)

    async def _synth(self, text: str) -> bytes:
        sig = phrase_cache.voice_signature(self.app.config)
        cached = phrase_cache.lookup(text, sig)
        if cached:
            return phrase_cache.read_pcm(cached)
        if not self._engine_acquired:
            return b""  # worker still starting; the uplink phrase is skipped until cached
        return await self.app.voice.synthesize(text)
