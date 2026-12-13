"""Telephony carriers behind one interface, so core Jarvis never knows how a call is carried.

  CallTransport  a carrier/line: registers, places calls, receives calls
                 (SipTrunkTransport, BluetoothHfpTransport, GsmModemTransport)
  CallLeg        one live call on a carrier: 8 kHz int16 PCM in/out, DTMF, control

The Tailscale app path (PWA over private HTTPS/WSS) needs no carrier: it is the
ntfy ringer + /ws/voice, and stays available alongside whichever line is active.

Add a carrier with register_transport("name", factory) where factory(config_section)
returns a CallTransport.
"""

from __future__ import annotations

import asyncio
import importlib
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable

PHONE_RATE = 8000  # all CallLegs speak 8 kHz mono int16 little-endian


class CallLeg(ABC):
    id: str
    direction: str            # inbound | outbound
    remote_number: str
    state: str                # calling | ringing | incoming | active | ended
    end_reason: str
    status_code: int
    answered_at: float | None
    answered: asyncio.Event
    ended: asyncio.Event
    dtmf: asyncio.Queue

    @abstractmethod
    def play(self, pcm8k: bytes) -> None: ...

    @abstractmethod
    def flush(self) -> None: ...

    @abstractmethod
    def set_audio_handler(self, fn: Callable[[bytes], None]) -> None: ...

    @abstractmethod
    async def ring(self) -> None: ...

    @abstractmethod
    async def answer(self) -> None: ...

    @abstractmethod
    async def reject(self, code: int = 486) -> None: ...

    @abstractmethod
    async def hangup(self, reason: str = "local hangup") -> None: ...

    @abstractmethod
    def public(self) -> dict: ...

    @property
    def tx_level(self) -> float:
        return 0.0

    @property
    def queued_seconds(self) -> float:
        return 0.0


class CallTransport(ABC):
    kind = "abstract"
    label = "Abstract line"

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.on_incoming: Callable[[CallLeg], Awaitable[None]] | None = None
        self.on_status: Callable[[dict], None] | None = None

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    async def dial(self, number: str) -> CallLeg: ...

    @abstractmethod
    def status(self) -> dict:
        """{"state": ready|registered|registering|failed|stopped, "detail": str, ...}"""

    @property
    def ready(self) -> bool:
        return self.status().get("state") in ("ready", "registered")

    def _emit(self) -> None:
        if self.on_status:
            self.on_status(self.status())


_BUILTIN = {
    "sip": "jarvis.comms.lines.sip_trunk:SipTrunkTransport",
    "bluetooth_hfp": "jarvis.comms.lines.bluetooth_hfp:BluetoothHfpTransport",
    "gsm_modem": "jarvis.comms.lines.gsm_modem:GsmModemTransport",
}
_TRANSPORTS: dict[str, Callable[[dict], CallTransport]] = {}


def register_transport(kind: str, factory: Callable[[dict], CallTransport]) -> None:
    _TRANSPORTS[kind] = factory


def available_transports() -> list[str]:
    return sorted(set(_BUILTIN) | set(_TRANSPORTS))


def create_transport(kind: str, cfg: dict) -> CallTransport:
    factory = _TRANSPORTS.get(kind)
    if factory is None:
        if kind not in _BUILTIN:
            raise KeyError(f"unknown call transport '{kind}' (available: {', '.join(available_transports())})")
        module, _, cls = _BUILTIN[kind].partition(":")
        factory = getattr(importlib.import_module(module), cls)  # imported lazily: idle RAM stays flat
    return factory(cfg)
