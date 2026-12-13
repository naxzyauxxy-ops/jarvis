"""Shared CallLeg implementation for hardware carriers (GSM modem, Bluetooth HFP phone)."""

from __future__ import annotations

import asyncio
import logging
import secrets
import threading
import time
from collections.abc import Awaitable, Callable

from ..transports import CallLeg

log = logging.getLogger(__name__)


class BufferedLeg(CallLeg):
    """Call state + a thread-safe 8 kHz playback buffer drained by the carrier's audio clock."""

    def __init__(self, direction: str, remote_number: str,
                 controls: dict[str, Callable[..., Awaitable[None]]] | None = None):
        self.id = secrets.token_hex(6)
        self.direction = direction
        self.remote_number = remote_number
        self.state = "calling" if direction == "outbound" else "incoming"
        self.end_reason = ""
        self.status_code = 0
        self.created = time.time()
        self.answered_at: float | None = None
        self.answered = asyncio.Event()
        self.ended = asyncio.Event()
        self.dtmf: asyncio.Queue[str] = asyncio.Queue()
        self._controls = controls or {}
        self._out = bytearray()
        self._lock = threading.Lock()
        self._on_audio: Callable[[bytes], None] | None = None
        self._level = 0.0

    # ----- audio -------------------------------------------------------------
    def play(self, pcm8k: bytes) -> None:
        with self._lock:
            self._out.extend(pcm8k)

    def flush(self) -> None:
        with self._lock:
            self._out.clear()

    def pull(self, nbytes: int) -> bytes:
        """Called by the audio clock (any thread): next chunk, zero-padded."""
        with self._lock:
            chunk = bytes(self._out[:nbytes])
            del self._out[:nbytes]
        if chunk:
            mv = memoryview(chunk[: len(chunk) & ~1]).cast("h")
            self._level = min(1.0, max((abs(s) for s in mv), default=0) / 20000.0)
        else:
            self._level = 0.0
        return chunk + b"\x00" * (nbytes - len(chunk))

    def set_audio_handler(self, fn: Callable[[bytes], None]) -> None:
        self._on_audio = fn

    def deliver(self, pcm8k: bytes) -> None:
        if self._on_audio and self.state == "active":
            try:
                self._on_audio(pcm8k)
            except Exception:  # noqa: BLE001
                log.exception("audio handler failed")

    @property
    def tx_level(self) -> float:
        return self._level

    @property
    def queued_seconds(self) -> float:
        return len(self._out) / 16000.0

    # ----- control -----------------------------------------------------------
    async def _ctl(self, name: str, *args) -> None:
        fn = self._controls.get(name)
        if fn:
            await fn(self, *args)

    async def ring(self) -> None:
        return None  # the handset/modem is already ringing

    async def answer(self) -> None:
        if self.state == "incoming":
            await self._ctl("answer")

    async def reject(self, code: int = 486) -> None:
        if self.state == "incoming":
            await self._ctl("hangup")
            self.mark_ended(f"rejected ({code})", code)

    async def hangup(self, reason: str = "local hangup") -> None:
        if self.state != "ended":
            await self._ctl("hangup")
            self.mark_ended(reason)

    def mark_active(self) -> None:
        if self.state in ("calling", "ringing", "incoming"):
            self.state = "active"
            self.answered_at = time.time()
            self.answered.set()

    def mark_ended(self, reason: str, code: int = 0) -> None:
        if self.state == "ended":
            return
        self.state, self.end_reason, self.status_code = "ended", reason, code
        self.flush()
        self.ended.set()
        self.answered.set()

    def public(self) -> dict:
        return {"id": self.id, "direction": self.direction, "number": self.remote_number, "state": self.state,
                "answered_at": self.answered_at, "end_reason": self.end_reason}
