"""PhoneBridge: connects the active telephony carrier (SIP trunk, Bluetooth phone, GSM modem)
to Jarvis's voice pipeline, with the security policy for real phone numbers.

Security boundaries (safe defaults):
  * Jarvis only ever dials YOUR number (telephony.my_number). Neither Claude nor a remote
    device can make it dial anything else, so there is no toll-fraud path.
  * Inbound: only callers in telephony.allowed_callers (default: your number) are answered;
    everyone else is rejected without the line ever being picked up. Caller ID can be spoofed
    on the phone network, so a DTMF access code (telephony.pin) is required before Jarvis acts
    on anything; without a PIN configured, inbound phone calls are limited to read-only tools.
  * Phone calls never approve elevated actions (unless telephony.can_approve_elevated).
  * Kill switch / paused remote access reject inbound calls and stop outbound calls.
  * Every call is capped at telephony.max_call_minutes to bound per-minute charges.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import re
import time

from .. import audit
from ..security.permissions import ActionContext, Tier
from ..voice import phrase_cache
from .channels import LegChannel
from .notify import Ringer
from .sip import g711
from .sip.message import normalize_number, numbers_match
from .transports import CallLeg, CallTransport, create_transport

log = logging.getLogger(__name__)


def mask(number: str) -> str:
    n = normalize_number(number)
    return n[:2] + "•" * max(0, len(n) - 6) + n[-4:] if len(n) > 6 else (n or "unknown")


def format_dial(number: str, template: str) -> str:
    e164 = normalize_number(number)
    digits = re.sub(r"\D", "", e164)
    return (template or "{e164}").format(e164=e164, digits=digits)


class PhoneBridge:
    def __init__(self, app):
        self.app = app
        self.config = app.config
        self.transport: CallTransport | None = None
        self.legs: dict[str, CallLeg] = {}          # jarvis call id -> leg
        self.active: dict | None = None             # HUD info about the current phone call
        self.error = ""
        self._last_test = 0.0
        self._lock = asyncio.Lock()

    # ----- lifecycle -------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self.config.get("telephony.enabled"))

    @property
    def ready(self) -> bool:
        return self.transport is not None and self.transport.ready

    async def start(self) -> None:
        async with self._lock:
            await self._stop()
            self.error = ""
            if not self.enabled:
                self._publish()
                return
            kind = self.config.get("telephony.transport", "sip")
            section = {"sip": "sip", "gsm_modem": "gsm", "bluetooth_hfp": "hfp"}.get(kind, kind)
            try:
                t = create_transport(kind, self.config.get(f"telephony.{section}", {}) or {})
            except (KeyError, ValueError, TypeError, ImportError) as e:
                self.error = str(e)
                log.warning("telephony disabled: %s", e)
                self._publish()
                return
            t.on_incoming = self._incoming
            t.on_status = lambda _s: self._publish()
            self.transport = t
            try:
                await t.start()
            except Exception as e:  # noqa: BLE001
                self.error = str(e)
                log.exception("telephony start failed")
            self._publish()

    async def stop(self) -> None:
        async with self._lock:
            await self._stop()

    async def _stop(self) -> None:
        if self.transport:
            with contextlib.suppress(Exception):
                await self.transport.stop()
            self.transport = None

    def status(self) -> dict:
        line = self.transport.status() if self.transport else {"state": "disabled" if not self.enabled else "failed",
                                                               "detail": self.error}
        if self.error and line.get("state") not in ("registered", "ready"):
            line = {**line, "detail": self.error or line.get("detail", "")}
        return {"enabled": self.enabled, "transport": self.config.get("telephony.transport", "sip"),
                "my_number": mask(self.config.get("telephony.my_number", "")) if self.config.get("telephony.my_number") else "",
                "route": self.config.get("telephony.route", "phone"), "line": line, "active": self.active,
                "pin_set": bool(self.config.get("telephony.pin"))}

    def _publish(self) -> None:
        self.app.bus.publish("telephony", **self.status())

    # ----- outbound: Jarvis calls you ----------------------------------------------------
    def my_number(self) -> str:
        n = normalize_number(self.config.get("telephony.my_number", ""))
        return n if len(re.sub(r"\D", "", n)) >= 6 else ""

    async def call_user(self, call) -> tuple[bool, str]:
        """Dial telephony.my_number for a CallManager call; runs the session when answered."""
        number = self.my_number()
        if not number:
            return False, "telephony.my_number is not set"
        if not self.ready:
            return False, f"phone line not ready ({self.status()['line'].get('detail') or 'offline'})"
        if self.app.active_call is not None or self.legs:
            return False, "already on a call"
        try:
            leg = await self.transport.dial(format_dial(number, self.config.get("telephony.dial_template", "{e164}")))
        except (OSError, ValueError) as e:
            return False, str(e)
        self.legs[call.id] = leg
        audit.record("phone_dial", "jarvis", call=call.id, to=mask(number))
        self._set_active(leg, call.id)
        asyncio.create_task(self._outbound(call, leg))
        return True, f"dialling {mask(number)}"

    async def _outbound(self, call, leg: CallLeg) -> None:
        try:
            timeout = float(self.config.get("calls.ring_timeout_s", 60))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(leg.answered.wait(), timeout)
            if leg.state != "active":
                if leg.state != "ended":
                    await leg.hangup("no answer")
                if leg.status_code in (486, 600, 603) or leg.end_reason in ("busy", "declined"):
                    self.app.calls.decline(call.id, "phone")
                audit.record("phone_unanswered", "jarvis", call=call.id, why=leg.end_reason)
                return
            self._set_active(leg, call.id)
            answered = self.app.calls.answer(call.id, f"phone:{mask(leg.remote_number)}")
            if answered is None or self.app.active_call is not None:
                await leg.hangup("answered elsewhere")
                return
            tier = Tier.parse(self.config.get("telephony.max_tier", "standard"))
            if self.config.get("telephony.pin") and self.config.get("telephony.pin_on_outbound"):
                if not await self._pin_gate(leg):
                    await leg.hangup("access denied")
                    return
            await self._run_session(leg, answered, tier, f"phone:{mask(self.my_number())}")
        finally:
            self.legs.pop(call.id, None)
            self._set_active(None)

    async def cancel(self, call) -> None:
        """CallManager: the call was answered in the app, declined, or timed out: stop ringing the cell."""
        leg = self.legs.get(call.id)
        if leg and leg.state in ("calling", "ringing"):
            await leg.hangup("cancelled")

    # ----- inbound: you call Jarvis --------------------------------------------------------
    def _caller_allowed(self, number: str) -> bool:
        allowed = [n for n in self.config.get("telephony.allowed_callers", []) or [] if str(n).strip()]
        if not allowed and self.my_number():
            allowed = [self.my_number()]
        if "*" in allowed:
            return True
        return any(numbers_match(number, a) for a in allowed)

    async def _incoming(self, leg: CallLeg) -> None:
        who = mask(leg.remote_number)
        why = None
        if not self.config.get("telephony.allow_inbound", True):
            why = "inbound calls disabled"
        elif self.app.broker.kill_switch:
            why = "kill switch engaged"
        elif self.config.get("remote.paused"):
            why = "remote access paused"
        elif self.app.active_call is not None or self.legs:
            why = "busy"
        elif not self._caller_allowed(leg.remote_number):
            why = "caller not on the allow-list"
        if why:
            audit.record("phone_inbound_rejected", f"phone:{who}", why=why)
            self.app.bus.publish("call_suppressed", reason=f"Phone call from {who}", why=why)
            await leg.reject(486 if why == "busy" else 603)
            return
        await leg.ring()
        await asyncio.sleep(float(self.config.get("telephony.answer_delay_s", 1.0)))
        if leg.state != "incoming":
            return
        await leg.answer()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(leg.answered.wait(), 10)
        if leg.state != "active":
            return
        audit.record("phone_inbound", f"phone:{who}")
        voice = asyncio.create_task(self._acquire_voice())  # load models while the PIN is entered
        try:
            self._set_active(leg, None)
            if self.config.get("telephony.pin"):
                ok = await self._pin_gate(leg)
                if not ok:
                    audit.record("phone_pin_failed", f"phone:{who}")
                    await leg.hangup("access denied")
                    return
                tier = Tier.parse(self.config.get("telephony.max_tier", "standard"))
            else:
                tier = Tier.READ_ONLY
            call = self.app.calls.start_inbound(f"phone:{who}")
            self.legs[call.id] = leg
            self._set_active(leg, call.id)
            await self._run_session(leg, call, tier, f"phone:{who}")
        finally:
            asyncio.create_task(self._release_voice(voice))
            for k, v in list(self.legs.items()):
                if v is leg:
                    self.legs.pop(k, None)
            self._set_active(None)

    async def _acquire_voice(self) -> bool:
        try:
            await self.app.voice.acquire()
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _release_voice(self, task: asyncio.Task) -> None:
        # Never cancel an in-flight acquire (it holds a refcount); wait for it, then release, which
        # starts the engine's idle-unload countdown (default 60 s -> worker process exits).
        with contextlib.suppress(Exception):
            if await task:
                self.app.voice.release()

    async def _say(self, leg: CallLeg, template: str) -> None:
        text = phrase_cache.render(template, self.config)
        try:
            pcm = await self.app.voice.synthesize(text)
        except Exception:  # noqa: BLE001 - no voice: the PIN still works by keypad
            return
        leg.play(g711.down_24k_to_8k(pcm))

    async def _collect_digits(self, leg: CallLeg, length: int, timeout: float = 15.0) -> str | None:
        digits = ""
        deadline = time.monotonic() + timeout
        while leg.state == "active":
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return digits or None
            try:
                d = await asyncio.wait_for(leg.dtmf.get(), remaining)
            except TimeoutError:
                return digits or None
            leg.flush()  # stop the prompt once they start typing
            if d == "#":
                return digits
            if d == "*":
                digits = ""
                continue
            digits += d
            if len(digits) >= max(length, 12):
                return digits
            if len(digits) == length:
                with contextlib.suppress(TimeoutError):  # brief grace period for a trailing '#'
                    nxt = await asyncio.wait_for(leg.dtmf.get(), 1.5)
                    if nxt != "#":
                        digits += nxt
                        continue
                return digits
        return None

    async def _pin_gate(self, leg: CallLeg) -> bool:
        pin = str(self.config.get("telephony.pin", ""))
        while not leg.dtmf.empty():
            leg.dtmf.get_nowait()
        for _attempt in range(3):
            await self._say(leg, "Please enter your access code, followed by the hash key.")
            entered = await self._collect_digits(leg, len(pin))
            if leg.state != "active":
                return False
            if entered is not None and hmac.compare_digest(entered.encode(), pin.encode()):
                await self._say(leg, "Access granted.")
                return True
            await self._say(leg, "That code is incorrect.")
            await asyncio.sleep(1.2)
        await self._say(leg, "Access denied. Goodbye.")
        await asyncio.sleep(2.5)
        return False

    # ----- session ----------------------------------------------------------------------
    async def _run_session(self, leg: CallLeg, call, tier: Tier, actor: str) -> None:
        from ..voice.session import CallSession

        max_tier = min(tier, Tier.parse(self.config.get("permissions.max_tier", "standard")))
        ctx = ActionContext(actor=actor, max_tier=max_tier, channel="phone",
                            can_approve_elevated=bool(self.config.get("telephony.can_approve_elevated")))
        session = CallSession(self.app, LegChannel(leg, self.app.bus, call.id), call, ctx, mode="vad", phone=True)
        last_audio = [time.monotonic()]

        def on_audio(pcm8: bytes) -> None:
            last_audio[0] = time.monotonic()
            session.push_audio(g711.up_8k_to_16k(pcm8))

        leg.set_audio_handler(on_audio)
        self.app.active_call = session
        audit.record("voice_session_start", actor, call=call.id, direction=call.direction, channel="phone",
                     tier=max_tier.label)

        async def watch_line():
            await leg.ended.wait()
            await session.close(leg.end_reason or "line ended")

        async def watch_limit():
            await asyncio.sleep(float(self.config.get("telephony.max_call_minutes", 30)) * 60)
            session.say("We've reached the maximum call length. Goodbye.")
            await asyncio.sleep(4)
            await session.close("maximum call length")

        async def fill_gaps():
            # Many carriers stop sending RTP during silence (silence suppression / no comfort noise).
            # Feed the VAD real silence so it can tell the caller has finished speaking.
            silence = b"\x00" * 3200  # 100 ms @ 16 kHz
            while True:
                await asyncio.sleep(0.1)
                if time.monotonic() - last_audio[0] > 0.15:
                    session.push_audio(silence)

        watchers = [asyncio.create_task(watch_line()), asyncio.create_task(watch_limit()),
                    asyncio.create_task(fill_gaps())]
        try:
            await session.run()
        finally:
            for w in watchers:
                w.cancel()
            if self.app.active_call is session:
                self.app.active_call = None
            if leg.state != "ended":
                await asyncio.sleep(min(3.0, leg.queued_seconds))  # let the goodbye finish playing
                await leg.hangup("session ended")
            audit.record("voice_session_end", actor, call=call.id, channel="phone")

    def _set_active(self, leg: CallLeg | None, call_id: str | None = None) -> None:
        if leg is None:
            self.active = None
        else:
            self.active = {"call_id": call_id, "direction": leg.direction, "number": mask(leg.remote_number),
                           "state": leg.state, "answered_at": leg.answered_at}
        self._publish()

    async def hangup(self) -> bool:
        for leg in list(self.legs.values()):
            await leg.hangup("hung up from console")
            return True
        if self.app.active_call is not None and isinstance(getattr(self.app.active_call, "t", None), LegChannel):
            await self.app.active_call.close("hung up from console")
            return True
        return False

    async def test_call(self) -> dict:
        if time.time() - self._last_test < 20:
            return {"ok": False, "message": "Please wait a few seconds between test calls."}
        self._last_test = time.time()
        return await self.app.calls.place_call(
            "Test call to your cell from the console.", reason_key="phone-test",
            briefing="This is a test call over your phone line. The uplink is stable and all systems are nominal. "
                     "Speak whenever you like, or say goodbye to end the call.",
            force=True, only=("phone",))


class PhoneRinger(Ringer):
    """Ringer that dials your real phone number through the active carrier."""

    name = "phone"

    def __init__(self, bridge: PhoneBridge):
        self.bridge = bridge

    def available(self) -> bool:
        return self.bridge.enabled and self.bridge.ready and bool(self.bridge.my_number())

    async def ring(self, call, answer_url: str, details: str) -> tuple[bool, str]:
        return await self.bridge.call_user(call)

    async def cancel(self, call) -> None:
        await self.bridge.cancel(call)
