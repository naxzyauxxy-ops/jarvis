"""Duplex channels a CallSession talks through.

Audio contract with the session: inbound mono int16 @ 16 kHz, outbound @ 24 kHz.
  WebSocketChannel  the J.A.R.V.I.S. Comms PWA / desktop HUD over Tailscale HTTPS (WSS)
  LegChannel        a real phone call (SIP trunk, Bluetooth HFP phone, GSM modem) at 8 kHz
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod

from .sip import g711


class SessionChannel(ABC):
    name = "abstract"

    @abstractmethod
    async def send_audio(self, pcm24k: bytes) -> None: ...

    @abstractmethod
    async def send_control(self, message: dict) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    @property
    @abstractmethod
    def closed(self) -> bool: ...


class WebSocketChannel(SessionChannel):
    """Full-duplex audio over an authenticated WebSocket (served privately via Tailscale HTTPS).

    The browser captures with getUserMedia({echoCancellation, noiseSuppression,
    autoGainControl}) so its acoustic echo canceller keeps Jarvis's own voice
    out of the mic, enabling natural barge-in.
    """

    name = "app"
    CHUNK = 24000 * 2 // 5  # 200 ms per frame

    def __init__(self, ws):
        self.ws = ws

    async def send_audio(self, pcm24k: bytes) -> None:
        for i in range(0, len(pcm24k), self.CHUNK):
            if self.ws.closed:
                return
            await self.ws.send_bytes(pcm24k[i:i + self.CHUNK])

    async def send_control(self, message: dict) -> None:
        if not self.ws.closed:
            await self.ws.send_str(json.dumps(message))

    async def close(self) -> None:
        if not self.ws.closed:
            await self.ws.close()

    @property
    def closed(self) -> bool:
        return self.ws.closed


class LegChannel(SessionChannel):
    """Bridges a CallSession to a phone CallLeg: 24 kHz TTS -> 8 kHz line, events -> HUD bus."""

    name = "phone"

    def __init__(self, leg, bus, call_id: str):
        self.leg = leg
        self.bus = bus
        self.call_id = call_id

    async def send_audio(self, pcm24k: bytes) -> None:
        if self.leg.state != "ended":
            self.leg.play(g711.down_24k_to_8k(pcm24k))

    async def send_control(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "flush":
            self.leg.flush()
        elif kind == "level":
            self.bus.publish("audio_level", call_id=self.call_id, mic=message.get("mic", 0.0),
                             out=round(self.leg.tx_level, 3))
        elif kind == "transcript":
            self.bus.publish("call_transcript", call_id=self.call_id, role=message.get("role"),
                             text=message.get("text", ""))
        elif kind == "error":
            self.bus.publish("call_transcript", call_id=self.call_id, role="system", text=message.get("message", ""))

    async def close(self) -> None:
        await self.leg.hangup("session closed")

    @property
    def closed(self) -> bool:
        return self.leg.state == "ended"
