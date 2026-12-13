"""The J.A.R.V.I.S. daemon: wires every subsystem together around one asyncio loop."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from aiohttp import web

from . import __version__, audit
from .brain.claude import Brain, BrainUnavailable
from .brain.tools import Toolbox
from .comms.calls import CallManager
from .comms.notify import NtfyRinger
from .comms.phone import PhoneBridge, PhoneRinger
from .config import Config
from .events import EventBus
from .security.auth import AuthManager, Session
from .security.permissions import ActionContext, ApprovalBroker, Tier
from .server.http import create_app
from .system import autostart
from .system.telemetry import Telemetry
from .tasks.manager import Task, TaskManager
from .tasks.scheduler import Scheduler
from .voice import phrase_cache
from .voice.engine import VoiceEngine

log = logging.getLogger(__name__)


class Jarvis:
    def __init__(self, config: Config | None = None):
        self.config = config or Config()
        self.bus = EventBus()
        self.auth = AuthManager(self.config)
        self.broker = ApprovalBroker(self.config, self.bus)
        self.voice = VoiceEngine(self.config, self.bus)
        self.telemetry = Telemetry(self.bus, self.config, extra_fn=self._telemetry_extra)
        self.tasks = TaskManager(self.config, self.bus)
        self.scheduler = Scheduler(self.config, self.bus)
        self.phone = PhoneBridge(self)
        self.calls = CallManager(self.config, self.bus, [PhoneRinger(self.phone), NtfyRinger(self.config)],
                                 is_killed=lambda: self.broker.kill_switch)
        self.toolbox = Toolbox(self)
        self.brain = Brain(self.config, self.bus, self.toolbox)
        self.ws_clients: dict[Any, Session] = {}
        self.voice_sockets: dict[Any, Session] = {}
        self.active_call = None
        self.hud_launcher = None  # set by the desktop shell
        self.started = time.time()
        self._runner: web.AppRunner | None = None
        self.port = int(self.config.get("server.port", 8765))

        self.tasks.on_finished.append(self._on_task_finished)
        self.scheduler.runner = self._run_schedule

    # ----- lifecycle ---------------------------------------------------
    async def start(self) -> None:
        app = create_app(self)
        self._runner = web.AppRunner(app, access_log=None, handle_signals=False)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host="127.0.0.1", port=self.port, reuse_address=False)
        await site.start()
        self.scheduler.start()
        await self.phone.start()  # registers the SIP line (or opens the modem / phone) if enabled
        self._trimmer = asyncio.create_task(self._idle_trimmer())
        audit.record("daemon_start", "system", version=__version__, port=self.port)
        log.info("J.A.R.V.I.S. %s online at http://127.0.0.1:%d", __version__, self.port)

    async def stop(self) -> None:
        if getattr(self, "_trimmer", None):
            self._trimmer.cancel()
        await self.scheduler.stop()
        self.tasks.cancel_all()
        if self.active_call:
            await self.active_call.close("shutdown")
        await self.phone.stop()
        await self.voice.shutdown()
        if self._runner:
            await self._runner.cleanup()
        audit.record("daemon_stop", "system")

    async def _idle_trimmer(self) -> None:
        """Once everything is quiet (no HUD, no call, no tasks), hand idle pages back to the OS.

        Wakes every 2 minutes (negligible CPU) and trims at most once per quiet period, so the
        tray-idle working set returns to its floor after Claude / HUD activity.
        """
        from .system.memory import trim

        trimmed = False
        while True:
            await asyncio.sleep(120)
            quiet = not self.ws_clients and self.active_call is None and self.tasks.active_count() == 0 \
                and not self.voice.alive and not self.phone.legs
            if quiet and not trimmed:
                trim()
                trimmed = True
            elif not quiet:
                trimmed = False

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/#t={self.auth.local_token}"

    def open_hud(self) -> None:
        if self.hud_launcher:
            self.hud_launcher(self.local_url)
        else:
            import webbrowser

            webbrowser.open(self.local_url)

    # ----- state -------------------------------------------------------
    def flags(self) -> dict:
        return {
            "kill_switch": self.broker.kill_switch,
            "remote_paused": bool(self.config.get("remote.paused")),
            "dnd": bool(self.config.get("calls.dnd")),
        }

    def _telemetry_extra(self) -> dict:
        return {"voice": self.voice.snapshot(), "tasks_active": self.tasks.active_count(),
                "remote_clients": sum(1 for s in self.ws_clients.values() if not s.is_local),
                "usage": self.brain.usage}

    def snapshot(self, s: Session) -> dict:
        return {
            "version": __version__,
            "session": {"kind": s.kind, "name": s.name, "tier": s.max_tier.label, "local": s.is_local},
            "setup_complete": bool(self.config.get("setup_complete")),
            "config": self.config.public_view() if s.is_local else {
                "user_title": self.config.get("user_title"), "model": self.config.get("model")},
            "flags": self.flags(),
            "tasks": self.tasks.snapshot(),
            "calls": self.calls.snapshot(),
            "approvals": self.broker.snapshot(),
            "schedules": self.scheduler.snapshot(),
            "voice": self.voice.snapshot(),
            "telephony": self.phone.status(),
            "devices": self.auth.list_devices() if s.is_local else [],
            "autostart": autostart.is_enabled(),
            "uptime": time.time() - self.started,
            "recent": list(self.bus.recent)[-60:],
            "ntfy": {"server": self.config.get("calls.ntfy_server"), "topic": self.config.get("calls.ntfy_topic")} if s.is_local else {},
        }

    def apply_settings(self, changes: dict) -> set[str]:
        applied = self.config.update(changes)
        if "autostart" in applied:
            autostart.set_enabled(bool(self.config.get("autostart")))
        if any(k.startswith("voice.") for k in applied):
            asyncio.create_task(self.voice.shutdown())  # next call starts with the new voice settings
        if any(k.startswith("telephony.") and k.split(".")[1] in ("enabled", "transport", "sip", "hfp", "gsm")
               for k in applied):
            asyncio.create_task(self.phone.start())  # re-register / reopen the line with new settings
        elif any(k.startswith("telephony.") for k in applied):
            self.phone._publish()
        self.bus.publish("config", config=self.config.public_view())
        return applied

    async def set_flags(self, s: Session, data: dict) -> dict:
        if "kill_switch" in data:
            on = bool(data["kill_switch"])
            if not on and not s.is_local:
                raise PermissionError("The kill switch can only be released from the desktop.")
            await self.set_kill_switch(on, s.actor)
        if "remote_paused" in data:
            paused = bool(data["remote_paused"])
            if not paused and not s.is_local:
                raise PermissionError("Remote access can only be resumed from the desktop.")
            await self.set_remote_paused(paused, s.actor)
        if "dnd" in data:
            self.config.set("calls.dnd", bool(data["dnd"]))
            audit.record("dnd", s.actor, on=bool(data["dnd"]))
        flags = self.flags()
        self.bus.publish("flags", **flags)
        return flags

    async def set_kill_switch(self, on: bool, actor: str) -> None:
        self.broker.kill_switch = on
        audit.record("kill_switch", actor, on=on)
        if on:
            self.broker.deny_all()
            n = self.tasks.cancel_all()
            if self.active_call:
                await self.active_call.close("kill switch")
            await self.phone.hangup()
            await self.set_remote_paused(True, actor)
            if self.config.get("remote.serve_off_on_kill"):
                from .system import tailscale

                asyncio.create_task(tailscale.serve_off())
            self._play_cached("Kill switch engaged. All operations halted.")
            log.warning("KILL SWITCH engaged by %s (%d tasks cancelled)", actor, n)
        self.bus.publish("flags", **self.flags())

    async def set_remote_paused(self, paused: bool, actor: str) -> None:
        self.config.set("remote.paused", paused)
        audit.record("remote_paused", actor, paused=paused)
        if paused:
            for ws, sess in list(self.ws_clients.items()) + list(self.voice_sockets.items()):
                if not sess.is_local:
                    await ws.close()
        self.bus.publish("flags", **self.flags())

    async def close_device_sockets(self, device_id: str) -> None:
        for ws, sess in list(self.ws_clients.items()) + list(self.voice_sockets.items()):
            if sess.device_id == device_id:
                await ws.close()

    def _play_cached(self, template: str) -> None:
        p = phrase_cache.lookup(phrase_cache.render(template, self.config), phrase_cache.voice_signature(self.config))
        if p:
            try:
                phrase_cache.play_local(p)
            except Exception:  # noqa: BLE001
                pass

    # ----- autonomous behaviour -----------------------------------------
    async def _on_task_finished(self, task: Task) -> None:
        ok = task.status == "succeeded"
        self._play_cached("Claude Code build finished, {title}." if ok else "I'm afraid the task failed, {title}.")
        if ok and not self.config.get("calls.call_on_task_complete"):
            return
        if not ok and not self.config.get("calls.call_on_task_failed"):
            return
        minutes = max(1, round(((task.finished or time.time()) - (task.started or task.created)) / 60))
        title = self.config.get("user_title", "sir")
        summary = _first_sentences(task.result, 2) or "No summary was returned."
        briefing = (f"{title.capitalize()}, the Claude Code task, {task.title}, "
                    f"{'has completed' if ok else 'has failed'} after {minutes} minute{'s' if minutes != 1 else ''}. {summary}")
        context = f"Claude Code task {task.id} '{task.title}' {task.status}. Full result: {task.result[:3000]}"
        await self.calls.place_call(f"Claude Code task {'complete' if ok else 'failed'}: {task.title}",
                                    reason_key=f"task:{'ok' if ok else 'fail'}", briefing=briefing,
                                    context=context, is_failure=not ok)

    async def _run_schedule(self, entry: dict) -> None:
        action, text = entry["action"], entry["text"]
        ctx = ActionContext(actor=f"schedule:{entry['name']}", max_tier=min(Tier.STANDARD, Tier.parse(
            self.config.get("permissions.max_tier"))), channel="schedule", can_approve_elevated=False)
        if self.broker.kill_switch:
            return
        if action == "call":
            await self.calls.place_call(text, reason_key=f"schedule:{entry['id']}", briefing=text)
        elif action == "claude_code":
            await self.tasks.submit_claude_code(text, None, ctx.actor, title=entry["name"])
        elif action == "routine":
            res = await self.toolbox.run("run_routine", {"name": text}, ctx)
            if self.config.get("calls.call_on_schedule"):
                await self.calls.place_call(f"Routine {text} finished", reason_key=f"schedule:{entry['id']}",
                                            briefing=f"The routine {text} has finished. {_first_sentences(res.text, 1)}",
                                            is_failure=res.error)
        elif action == "prompt":
            try:
                reply = await self.brain.ask(f"schedule:{entry['id']}", text, ctx,
                                             effort=self.config.get("effort", "medium"))
            except BrainUnavailable as e:
                reply = f"I couldn't run the scheduled check: {e}"
            self.bus.publish("schedule_result", id=entry["id"], text=reply)
            if self.config.get("calls.call_on_schedule"):
                await self.calls.place_call(f"Scheduled: {entry['name']}", reason_key=f"schedule:{entry['id']}",
                                            briefing=reply[:600], context=f"Scheduled job '{entry['name']}': {text}")


def _first_sentences(text: str, n: int) -> str:
    import re

    text = re.sub(r"[`*#>_]+", "", (text or "")).strip()
    parts = re.split(r"(?<=[.!?])\s+", text)
    return " ".join(parts[:n])[:400]
