"""SipTrunkTransport: your own phone number on any pay-as-you-go SIP trunk."""

from __future__ import annotations

import logging

from ..sip.ua import SipCall, SipSettings, SipUserAgent
from ..transports import CallLeg, CallTransport

log = logging.getLogger(__name__)

_FIELDS = set(SipSettings.__dataclass_fields__)


class SipTrunkTransport(CallTransport):
    kind = "sip"
    label = "SIP trunk"

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        if not cfg.get("server"):
            raise ValueError("SIP server is not configured")
        self.settings = SipSettings(**{k: v for k, v in cfg.items() if k in _FIELDS})
        self.ua = SipUserAgent(self.settings, on_incoming=self._incoming, on_state=lambda _s: self._emit())

    async def start(self) -> None:
        await self.ua.start()

    async def stop(self) -> None:
        await self.ua.stop()

    async def dial(self, number: str) -> CallLeg:
        return await self.ua.dial(number)

    async def _incoming(self, call: SipCall, _req) -> None:
        if self.on_incoming is None:
            await call.reject(480)
            return
        await self.on_incoming(call)

    def status(self) -> dict:
        st = self.ua.status()
        state = {"registered": "registered", "ready": "ready", "registering": "registering",
                 "failed": "failed"}.get(st["state"], "stopped")
        detail = st["reason"] or (f"{st['server']} · {st['transport'].upper()}"
                                  + (f" · public {st['public_addr']}" if st["public_addr"] else ""))
        return {"kind": self.kind, "label": self.label, "state": state, "detail": detail,
                "expires_at": st["expires_at"], "since": st["since"], "server": st["server"],
                "transport": st["transport"], "public_addr": st["public_addr"], "local_addr": st["local_addr"]}
