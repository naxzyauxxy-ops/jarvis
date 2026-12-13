"""Call manager: outbound alerts (Jarvis -> you) and inbound calls (you -> Jarvis).

Safety valves so a crash loop can never spam your phone:
  * Do-Not-Disturb and quiet hours (failures may optionally bypass quiet hours)
  * per-reason cooldown (default 5 min) — suppressed alerts are rolled up into
    the next call's briefing instead of ringing again
  * a global hourly cap (default 6 calls/hour)
  * the kill switch refuses every outbound call
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import quote

from .. import audit
from ..voice import phrase_cache

log = logging.getLogger(__name__)


@dataclass
class Call:
    id: str
    direction: str            # outbound | inbound
    reason: str
    briefing: str = ""
    context: str = ""
    state: str = "ringing"    # ringing | active | ended | missed | declined
    created: float = field(default_factory=time.time)
    answered_at: float | None = None
    ended_at: float | None = None
    actor: str = "jarvis"
    ringers: list = field(default_factory=list, repr=False)

    def public(self) -> dict:
        return {k: getattr(self, k) for k in ("id", "direction", "reason", "state", "created", "answered_at", "ended_at", "actor")}


def in_quiet_hours(start: str, end: str, now: datetime) -> bool:
    def mins(s: str) -> int:
        h, m = s.split(":")
        return int(h) * 60 + int(m)

    s, e, n = mins(start), mins(end), now.hour * 60 + now.minute
    if s == e:
        return False
    return s <= n < e if s < e else (n >= s or n < e)


class CallManager:
    def __init__(self, config, bus, ringers, is_killed=lambda: False):
        self.config = config
        self.bus = bus
        self.ringers = ringers
        self.is_killed = is_killed
        self.calls: deque[Call] = deque(maxlen=50)
        self._last_by_key: dict[str, float] = {}
        self._history: deque[float] = deque(maxlen=100)
        self._suppressed: list[str] = []
        self._timeouts: dict[str, asyncio.Task] = {}

    # ----- policy ------------------------------------------------------
    def _blocked(self, reason_key: str, is_failure: bool, now: float) -> str | None:
        c = self.config.get("calls", {})
        if self.is_killed():
            return "kill switch engaged"
        if c.get("dnd"):
            return "do not disturb is on"
        if c.get("quiet_hours_enabled") and in_quiet_hours(c.get("quiet_start", "23:00"), c.get("quiet_end", "07:00"),
                                                           datetime.fromtimestamp(now)):
            if not (is_failure and c.get("failures_bypass_quiet_hours")):
                return "quiet hours"
        last = self._last_by_key.get(reason_key)
        if last and now - last < float(c.get("cooldown_s", 300)):
            return "cooldown"
        recent = [t for t in self._history if now - t < 3600]
        if len(recent) >= int(c.get("max_per_hour", 6)):
            return "hourly call limit reached"
        if any(call.state in ("ringing", "active") for call in self.calls):
            return "already on a call"
        return None

    def answer_url(self, call_id: str) -> str:
        base = (self.config.get("remote.public_url") or "").rstrip("/")
        return f"{base}/comms/?call={quote(call_id)}" if base else ""

    # ----- outbound ----------------------------------------------------
    def _select_ringers(self, only=None) -> list:
        """Which ringers alert the user: telephony.route = phone | app | both (phone falls back to app)."""
        def avail(r) -> bool:
            return getattr(r, "available", lambda: True)()

        if only:
            return [r for r in self.ringers if r.name in only and avail(r)]
        route = self.config.get("telephony.route", "phone") if self.config.get("telephony.enabled") else "app"
        phone = [r for r in self.ringers if r.name == "phone" and avail(r)]
        app = [r for r in self.ringers if r.name != "phone" and avail(r)]
        if route == "phone" and phone:
            return phone
        if route == "both":
            return phone + app
        return app

    async def place_call(self, reason: str, reason_key: str = "general", briefing: str = "", context: str = "",
                         is_failure: bool = False, force: bool = False, only=None) -> dict:
        now = time.time()
        blocked = None if force and not self.is_killed() else self._blocked(reason_key, is_failure, now)
        if force and not blocked and any(call.state in ("ringing", "active") for call in self.calls):
            blocked = "already on a call"
        ringers = self._select_ringers(only)
        if not blocked and not ringers:
            blocked = "phone line not ready" if only else "no way to reach you is configured"
        if blocked and only:
            return {"ok": False, "message": f"Call not placed ({blocked})."}
        if blocked:
            self._suppressed.append(reason)
            del self._suppressed[:-10]
            audit.record("call_suppressed", "jarvis", reason=reason, why=blocked)
            self.bus.publish("call_suppressed", reason=reason, why=blocked)
            return {"ok": False, "message": f"Call not placed ({blocked}); I'll mention it next time."}
        if self._suppressed:
            briefing = (briefing + " Also, while you were unavailable: " + "; ".join(self._suppressed[-5:]) + ".").strip()
            self._suppressed.clear()
        call = Call(secrets.token_urlsafe(9), "outbound", reason, briefing or reason, context)
        self.calls.append(call)
        self._last_by_key[reason_key] = now
        self._history.append(now)
        audit.record("call_outbound", "jarvis", call=call.id, reason=reason)
        self.bus.publish("incoming_call", call=call.public(), reason=reason)
        details = reason if self.config.get("calls.include_details") else "Incoming call — tap Answer."
        results, oks = [], []
        call.ringers = ringers
        for r in ringers:
            ok, msg = await r.ring(call, self.answer_url(call.id), details)
            oks.append(ok)
            results.append(f"{r.name}: {msg if ok and r.name == 'phone' else ('ok' if ok else msg)}")
        if not any(oks) and all(r.name == "phone" for r in ringers):
            call.state, call.ended_at = "missed", time.time()
            audit.record("call_failed", "jarvis", call=call.id, why="; ".join(results))
            self.bus.publish("call_update", call=call.public())
            return {"ok": False, "call_id": call.id, "message": "Could not ring you (" + ", ".join(results) + ")."}
        self._play_local_ring()
        self._timeouts[call.id] = asyncio.create_task(self._ring_timeout(call))
        return {"ok": True, "call_id": call.id, "message": "Ringing the user's phone (" + ", ".join(results) + ")."}

    def _play_local_ring(self) -> None:
        text = phrase_cache.render("Incoming call, {title}.", self.config)
        p = phrase_cache.lookup(text, phrase_cache.voice_signature(self.config))
        if p:
            try:
                phrase_cache.play_local(p)
            except Exception:  # noqa: BLE001
                pass

    async def _ring_timeout(self, call: Call) -> None:
        await asyncio.sleep(float(self.config.get("calls.ring_timeout_s", 60)) + 5)
        if call.state == "ringing":
            call.state = "missed"
            call.ended_at = time.time()
            self._cancel_ringers(call)
            audit.record("call_missed", "jarvis", call=call.id)
            self.bus.publish("call_update", call=call.public())

    # ----- answering ---------------------------------------------------
    def answer(self, call_id: str, actor: str) -> Call | None:
        for call in self.calls:
            if call.id == call_id:
                if call.state == "missed" and time.time() - call.created < 3600:
                    call.briefing = "Returning your missed call. " + call.briefing
                elif call.state != "ringing":
                    return None
                call.state, call.answered_at, call.actor = "active", time.time(), actor
                t = self._timeouts.pop(call.id, None)
                if t:
                    t.cancel()
                self._cancel_ringers(call)
                audit.record("call_answered", actor, call=call.id)
                self.bus.publish("call_update", call=call.public())
                return call
        return None

    def _cancel_ringers(self, call: Call) -> None:
        for r in call.ringers:
            try:
                if hasattr(r, "cancel"):
                    asyncio.get_running_loop().create_task(r.cancel(call))
            except RuntimeError:
                pass

    def start_inbound(self, actor: str) -> Call:
        call = Call(secrets.token_urlsafe(9), "inbound", "user call", state="active", answered_at=time.time(), actor=actor)
        self.calls.append(call)
        audit.record("call_inbound", actor, call=call.id)
        self.bus.publish("call_update", call=call.public())
        return call

    def decline(self, call_id: str, actor: str) -> bool:
        for call in self.calls:
            if call.id == call_id and call.state == "ringing":
                call.state, call.ended_at = "declined", time.time()
                t = self._timeouts.pop(call.id, None)
                if t:
                    t.cancel()
                self._cancel_ringers(call)
                audit.record("call_declined", actor, call=call.id)
                self.bus.publish("call_update", call=call.public())
                return True
        return False

    def end(self, call: Call) -> None:
        if call.state == "active":
            call.state, call.ended_at = "ended", time.time()
            audit.record("call_ended", call.actor, call=call.id, seconds=round(call.ended_at - (call.answered_at or call.created)))
            self.bus.publish("call_update", call=call.public())

    def snapshot(self) -> list[dict]:
        return [c.public() for c in reversed(self.calls)][:20]
