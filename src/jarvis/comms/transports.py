"""Voice transports. The call session talks to an abstract transport so other
carriers (SIP softphone, USB GSM voice modem) can be plugged in later.

Audio contract: inbound = mono int16 @ 16 kHz, outbound = mono int16 @ 24 kHz.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Callable

INBOUND_RATE = 16000
OUTBOUND_RATE = 24000


class VoiceTransport(ABC):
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


class WebSocketTransport(VoiceTransport):
    """Full-duplex audio over an authenticated WebSocket (served privately via Tailscale HTTPS).

    The browser captures with getUserMedia({echoCancellation, noiseSuppression,
    autoGainControl}) so its acoustic echo canceller keeps Jarvis's own voice
    out of the mic — enabling natural barge-in.
    """

    name = "websocket"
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


# Plug-in registry for future carriers: register_transport("sip", factory)
_TRANSPORTS: dict[str, Callable[..., VoiceTransport]] = {"websocket": WebSocketTransport}


def register_transport(name: str, factory: Callable[..., VoiceTransport]) -> None:
    _TRANSPORTS[name] = factory


def get_transport(name: str) -> Callable[..., VoiceTransport]:
    return _TRANSPORTS[name]
