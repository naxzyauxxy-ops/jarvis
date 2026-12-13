"""Phone ringers. Default: ntfy (free, self-hostable) high-priority push with an Answer action.

Ringers are pluggable: anything implementing `Ringer.ring(call)` can alert the
user. comms.phone.PhoneRinger dials your real phone number through the active
telephony carrier (SIP trunk, Bluetooth phone, GSM modem).
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod

log = logging.getLogger(__name__)


class Ringer(ABC):
    name = "ringer"

    @abstractmethod
    async def ring(self, call, answer_url: str, details: str) -> tuple[bool, str]: ...

    def available(self) -> bool:
        return True

    async def cancel(self, call) -> None:  # optional: stop ringing (answered elsewhere / timed out)
        return None


class NtfyRinger(Ringer):
    name = "ntfy"

    def __init__(self, config):
        self.config = config

    async def ring(self, call, answer_url: str, details: str) -> tuple[bool, str]:
        import aiohttp

        server = (self.config.get("calls.ntfy_server") or "https://ntfy.sh").rstrip("/")
        topic = self.config.get("calls.ntfy_topic")
        if not topic:
            return False, "no ntfy topic configured"
        body = {
            "topic": topic,
            "title": "📞 J.A.R.V.I.S. is calling",
            "message": details or "Incoming call — tap Answer.",
            "priority": 5,
            "tags": ["telephone_receiver"],
        }
        if answer_url:
            body["click"] = answer_url
            body["actions"] = [{"action": "view", "label": "Answer", "url": answer_url, "clear": True}]
        headers = {}
        token = self.config.get("calls.ntfy_token")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s, \
                    s.post(server + "/", json=body, headers=headers) as r:
                if r.status >= 300:
                    return False, f"ntfy HTTP {r.status}: {(await r.text())[:200]}"
            return True, "ok"
        except Exception as e:  # noqa: BLE001
            log.warning("ntfy push failed: %s", e)
            return False, str(e)
