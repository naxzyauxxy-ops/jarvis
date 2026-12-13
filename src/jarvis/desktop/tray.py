"""System-tray shell (pystray). Runs in its own thread; actions hop onto the asyncio loop."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import threading

from .. import paths
from ..system import autostart
from .icon import reactor_image

log = logging.getLogger(__name__)


class Tray:
    def __init__(self, core, loop: asyncio.AbstractEventLoop, on_quit):
        self.core = core
        self.loop = loop
        self.on_quit = on_quit
        self.icon = None

    def _run_async(self, coro_fn):
        def handler(icon=None, item=None):
            asyncio.run_coroutine_threadsafe(coro_fn(), self.loop)
        return handler

    def _call(self, fn):
        def handler(icon=None, item=None):
            self.loop.call_soon_threadsafe(fn)
        return handler

    def start(self) -> bool:
        try:
            import pystray
        except Exception as e:  # noqa: BLE001
            log.info("tray unavailable: %s", e)
            return False
        from pystray import Menu, MenuItem as Item

        core = self.core

        def flag(name):
            return lambda item: core.flags()[name]

        async def toggle_remote():
            await core.set_remote_paused(not core.flags()["remote_paused"], "tray")

        async def toggle_kill():
            await core.set_kill_switch(not core.flags()["kill_switch"], "tray")
            self.refresh()

        def toggle_dnd():
            core.config.set("calls.dnd", not core.flags()["dnd"])
            core.bus.publish("flags", **core.flags())

        def toggle_autostart(icon, item):
            autostart.set_enabled(not autostart.is_enabled())
            core.config.set("autostart", autostart.is_enabled())

        def open_logs(icon, item):
            p = str(paths.logs_dir())
            if sys.platform == "win32":
                os.startfile(p)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", p])

        menu = Menu(
            Item("Open J.A.R.V.I.S. HUD", self._call(core.open_hud), default=True),
            Menu.SEPARATOR,
            Item("Do Not Disturb", self._call(toggle_dnd), checked=flag("dnd")),
            Item("Pause Remote Access", self._run_async(toggle_remote), checked=flag("remote_paused")),
            Item("KILL SWITCH", self._run_async(toggle_kill), checked=flag("kill_switch")),
            Menu.SEPARATOR,
            Item("Start with Windows", toggle_autostart, checked=lambda item: autostart.is_enabled(),
                 visible=sys.platform == "win32"),
            Item("Open logs folder", open_logs),
            Menu.SEPARATOR,
            Item("Quit", self._quit),
        )
        self.icon = pystray.Icon("JARVIS", reactor_image(64), "J.A.R.V.I.S. — online", menu)
        threading.Thread(target=self.icon.run, name="tray", daemon=True).start()
        return True

    def refresh(self) -> None:
        if not self.icon:
            return
        f = self.core.flags()
        state = "alert" if f["kill_switch"] else ("paused" if f["remote_paused"] else "normal")
        try:
            self.icon.icon = reactor_image(64, state)
            self.icon.title = "J.A.R.V.I.S. — " + ("KILL SWITCH" if f["kill_switch"] else "online")
        except Exception:  # noqa: BLE001
            pass

    def notify(self, title: str, message: str) -> None:
        if self.icon:
            try:
                self.icon.notify(message, title)
            except Exception:  # noqa: BLE001
                pass

    def _quit(self, icon, item):
        icon.stop()
        self.loop.call_soon_threadsafe(self.on_quit)
