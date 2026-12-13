"""BluetoothHfpTransport: a spare Android phone (with its own SIM) as Jarvis's phone line, for free.

  * Audio: pair the phone with the PC. Windows' built-in Bluetooth Hands-Free profile then
    exposes the phone's call audio as sound devices (names usually contain "Hands-Free");
    Jarvis streams them at 8 kHz (narrowband) or 16 kHz (mSBC wideband).
  * Control: Android Debug Bridge over USB or Wi-Fi debugging dials (CALL intent), answers
    (HEADSETHOOK) and hangs up (ENDCALL). Call state and caller ID come from a tiny watcher
    loop that runs *on the phone* and only prints when something changes, so the PC side
    is purely event-driven.

Requirements: Developer options -> USB debugging on the spare phone, `adb` (Android
platform-tools) installed, phone paired over Bluetooth with "Phone audio"/"Calls" enabled.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .audio_device import DeviceAudio
from .base import BufferedLeg
from ..transports import CallLeg, CallTransport

log = logging.getLogger(__name__)

# Runs on the phone: report telephony state lines only when they change.
WATCHER = (
    'p=""; while true; do '
    's=$(dumpsys telephony.registry | grep -E "mCallState=|mCallIncomingNumber=|Foreground call state|'
    'mForegroundCallState=" | head -n 6 | tr "\\n" " "); '
    'if [ "$s" != "$p" ]; then echo "STATE $s"; p="$s"; fi; sleep 1; done'
)
_CALL_STATE = re.compile(r"mCallState=(\d)")
_NUMBER = re.compile(r"mCallIncomingNumber=(\+?[0-9*#]*)")
_FG = re.compile(r"(?:Foreground call state:\s*|mForegroundCallState=)(\d)")
_NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_adb(configured: str = "") -> str | None:
    if configured and Path(configured).exists():
        return configured
    found = shutil.which("adb")
    if found:
        return found
    if sys.platform == "win32":
        cand = Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk" / "platform-tools" / "adb.exe"
        if cand.exists():
            return str(cand)
    return None


class BluetoothHfpTransport(CallTransport):
    kind = "bluetooth_hfp"
    label = "Bluetooth phone (HFP)"

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self.adb = find_adb(cfg.get("adb_path", ""))
        self.leg: BufferedLeg | None = None
        self.audio: DeviceAudio | None = None
        self._watcher: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._state, self._detail = "stopped", ""
        self._prev_call_state = 0
        self._precise_seen = False
        self._running = False

    def _base(self) -> list[str]:
        serial = self.cfg.get("serial", "")
        return [self.adb or "adb", *(["-s", serial] if serial else [])]

    async def _adb(self, *args: str, timeout: float = 10) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(*self._base(), *args, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT, creationflags=_NOWINDOW)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            return 124, "adb timed out"
        return proc.returncode or 0, out.decode("utf-8", "replace").strip()

    # ----- lifecycle -------------------------------------------------------------
    async def start(self) -> None:
        if not self.adb:
            self._set("failed", "adb not found: install Android platform-tools or set the adb path")
            return
        self._running = True
        code, out = await self._adb("get-state")
        if code != 0 or "device" not in out:
            self._set("failed", f"phone not connected over adb ({out[:120]})")
            return
        _, model = await self._adb("shell", "getprop", "ro.product.model")
        self._watcher = await asyncio.create_subprocess_exec(*self._base(), "shell", WATCHER,
                                                             stdout=asyncio.subprocess.PIPE,
                                                             stderr=asyncio.subprocess.DEVNULL, creationflags=_NOWINDOW)
        self._reader = asyncio.create_task(self._read_watcher())
        self._set("ready", f"{model or 'Android phone'} via adb · audio {self.cfg.get('input_device') or 'default'}")

    async def stop(self) -> None:
        self._running = False
        if self.leg and self.leg.state != "ended":
            await self.leg.hangup("line stopped")
        if self._reader:
            self._reader.cancel()
        if self._watcher and self._watcher.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._watcher.kill()
        self._set("stopped", "")

    def _set(self, state: str, detail: str) -> None:
        self._state, self._detail = state, detail
        log.info("bluetooth hfp: %s %s", state, detail)
        self._emit()

    def status(self) -> dict:
        return {"kind": self.kind, "label": self.label, "state": self._state, "detail": self._detail}

    async def _read_watcher(self) -> None:
        assert self._watcher and self._watcher.stdout
        while True:
            raw = await self._watcher.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("STATE"):
                self.on_state_line(line)
        if self._running:
            self._set("failed", "lost connection to the phone (adb)")
            if self.leg and self.leg.state != "ended":
                self._stop_audio()
                self.leg.mark_ended("phone disconnected")

    # ----- state machine ---------------------------------------------------------------
    def on_state_line(self, line: str) -> None:
        m = _CALL_STATE.search(line)
        if not m:
            return
        cs = int(m.group(1))                     # 0 idle, 1 ringing, 2 off-hook
        fg_m = _FG.search(line)
        fg = int(fg_m.group(1)) if fg_m else None  # precise: 1 active, 3 dialling, 4 alerting, 5 incoming
        if fg is not None:
            self._precise_seen = True
        number = (_NUMBER.search(line) or [None, ""])[1] if _NUMBER.search(line) else ""
        leg, prev = self.leg, self._prev_call_state
        self._prev_call_state = cs
        if cs == 1 and (leg is None or leg.state == "ended"):
            leg = self.leg = BufferedLeg("inbound", number, {"answer": self._answer, "hangup": self._hangup})
            asyncio.get_running_loop().create_task(self._offer(leg))
            return
        if leg is None or leg.state == "ended":
            return
        if cs == 0 and prev != 0:
            self._stop_audio()
            leg.mark_ended("call ended" if leg.state == "active" else
                           ("caller hung up before answer" if leg.direction == "inbound" else "no answer"))
            return
        if cs == 2:
            if leg.direction == "outbound" and leg.state in ("calling", "ringing"):
                if fg == 4:
                    leg.state = "ringing"
                elif fg == 1 or (fg is None and not self._precise_seen):
                    self._activate(leg)
            elif leg.direction == "inbound" and leg.state == "incoming":
                self._activate(leg)  # answered (by us or on the handset)

    def _activate(self, leg: BufferedLeg) -> None:
        try:
            self.audio = DeviceAudio(leg, self.cfg.get("input_device", "Hands-Free"),
                                     self.cfg.get("output_device", "Hands-Free"), int(self.cfg.get("sample_rate", 8000)))
            self.audio.start()
        except Exception as e:  # noqa: BLE001
            log.error("hands-free audio failed: %s", e)
            self.audio = None
        leg.mark_active()

    def _stop_audio(self) -> None:
        if self.audio:
            self.audio.stop()
            self.audio = None

    async def _offer(self, leg: BufferedLeg) -> None:
        if self.on_incoming is None:
            await leg.reject(480)
            return
        await self.on_incoming(leg)

    # ----- control -------------------------------------------------------------------
    async def dial(self, number: str) -> CallLeg:
        if self._state != "ready":
            raise OSError("Bluetooth phone line is not ready")
        if self.leg and self.leg.state != "ended":
            raise OSError("phone is busy")
        if not re.fullmatch(r"\+?[0-9]{3,20}", number):
            raise ValueError("invalid number")
        leg = self.leg = BufferedLeg("outbound", number, {"answer": self._answer, "hangup": self._hangup})
        code, out = await self._adb("shell", "am", "start", "-a", "android.intent.action.CALL", "-d", f"tel:{number}")
        if code != 0 or "Error" in out:
            leg.mark_ended(f"dial failed: {out[:120]}")
        return leg

    async def _answer(self, leg: BufferedLeg) -> None:
        await self._adb("shell", "input", "keyevent", "79")  # HEADSETHOOK answers a ringing call

    async def _hangup(self, leg: BufferedLeg) -> None:
        self._stop_audio()
        await self._adb("shell", "input", "keyevent", "6")   # ENDCALL
