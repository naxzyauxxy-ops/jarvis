"""GsmModemTransport: a spare SIM in a USB 3G/4G voice modem, driven by 3GPP 27.007 AT commands.

No subscription beyond whatever plan the SIM already has. Tested-by-design modem families:
  * Huawei E1550/E173/E3131 class: call audio on a second serial "voice" port
    (8 kHz 16-bit PCM after AT^DDSETEX=2)        -> audio = "serial"
  * SIMCom SIM7600 / Quectel EC25 class: call audio on a USB sound interface
    (UAC, after AT+CPCMREG=1 / AT+QPCMV=1,2)     -> audio = "device"
Add vendor-specific set-up with `init` (sent once at start) and `audio_on` (sent when a call connects).

Event-driven: a reader thread blocks on the serial port; nothing polls while idle. While a call
is being set up, AT+CLCC is queried once a second to learn the exact moment it is answered.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import threading
import time

from .audio_device import DeviceAudio
from .base import BufferedLeg
from ..transports import CallLeg, CallTransport

log = logging.getLogger(__name__)

FINAL = ("OK", "ERROR", "+CME ERROR", "+CMS ERROR", "NO CARRIER", "BUSY", "NO ANSWER", "NO DIALTONE")
URC_PREFIX = ("RING", "+CRING", "+CLIP", "^CEND", "^CONN", "^ORIG", "^CONF", "VOICE CALL", "+RXDTMF", "+DTMF",
              "+QTONEDET", "MISSED_CALL", "+COLP", "NO CARRIER", "BUSY", "NO ANSWER", "^RSSI", "^BOOT", "^MODE",
              "+CREG", "+CGREG", "^SRVST", "+CMTI", "RDY", "+CPIN", "^SIMST")
_CLIP = re.compile(r'\+CLIP:\s*"([^"]*)"')
_CLCC = re.compile(r"\+CLCC:\s*(\d+),(\d),(\d),(\d),(\d)(?:,\"([^\"]*)\")?")
_DTMF = re.compile(r"(?:\+RXDTMF|\+DTMF):\s*\"?([0-9*#A-D])|\+QTONEDET:\s*(\d+)")


def _open_serial(port: str, baud: int):
    import serial  # pyserial, imported only when this line is enabled

    return serial.Serial(port, baud, timeout=1)


class AtChannel:
    """One-command-at-a-time AT channel; anything that is not a reply is an unsolicited result."""

    def __init__(self, ser, loop: asyncio.AbstractEventLoop, on_urc):
        self.ser = ser
        self.loop = loop
        self.on_urc = on_urc
        self._lock = asyncio.Lock()
        self._pending: asyncio.Future | None = None
        self._lines: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._reader, name="at-reader", daemon=True)
        self._thread.start()

    def _reader(self) -> None:
        while not self._stop.is_set():
            try:
                raw = self.ser.readline()
            except Exception as e:  # noqa: BLE001
                if not self._stop.is_set():
                    self.loop.call_soon_threadsafe(self.on_urc, f"__ERROR__ {e}")
                return
            if raw:
                line = raw.decode("ascii", "replace").strip()
                if line:
                    self.loop.call_soon_threadsafe(self._line, line)

    def _line(self, line: str) -> None:
        waiting = self._pending is not None and not self._pending.done()
        if waiting and line.startswith(FINAL):
            self._pending.set_result((line, self._lines))
            return
        if line.startswith(URC_PREFIX) or not waiting:
            self.on_urc(line)
            return
        if not line.startswith("AT"):  # ignore command echo
            self._lines.append(line)

    async def command(self, cmd: str, timeout: float = 5.0) -> tuple[str, list[str]]:
        async with self._lock:
            self._lines = []
            self._pending = self.loop.create_future()
            await self.loop.run_in_executor(None, self.ser.write, (cmd + "\r").encode())
            try:
                return await asyncio.wait_for(self._pending, timeout)
            finally:
                self._pending = None

    async def send_raw(self, cmd: str) -> None:
        """Write without waiting for a reply (ATD: its result arrives as an event)."""
        async with self._lock:
            await self.loop.run_in_executor(None, self.ser.write, (cmd + "\r").encode())

    def close(self) -> None:
        self._stop.set()
        with contextlib.suppress(Exception):
            self.ser.close()


class SerialVoiceAudio:
    """Huawei-style voice port: raw 8 kHz int16 PCM, 320-byte frames every 20 ms."""

    def __init__(self, leg: BufferedLeg, port: str, open_serial=_open_serial):
        self.leg, self.port, self.open_serial = leg, port, open_serial
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.ser = None

    def start(self) -> None:
        self.ser = self.open_serial(self.port, 115200)
        loop = asyncio.get_running_loop()

        def reader():
            while not self._stop.is_set():
                try:
                    chunk = self.ser.read(320)
                except Exception:  # noqa: BLE001
                    return
                if chunk:
                    loop.call_soon_threadsafe(self.leg.deliver, chunk)

        def writer():
            nxt = time.perf_counter()
            while not self._stop.is_set():
                try:
                    self.ser.write(self.leg.pull(320))
                except Exception:  # noqa: BLE001
                    return
                nxt += 0.02
                time.sleep(max(0.0, nxt - time.perf_counter()))

        for fn in (reader, writer):
            t = threading.Thread(target=fn, daemon=True, name="modem-voice")
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        with contextlib.suppress(Exception):
            self.ser.close()


class GsmModemTransport(CallTransport):
    kind = "gsm_modem"
    label = "USB GSM modem"
    open_serial = staticmethod(_open_serial)

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        if not cfg.get("port"):
            raise ValueError("modem control port (e.g. COM5) is not configured")
        self.at: AtChannel | None = None
        self.leg: BufferedLeg | None = None
        self.audio = None
        self._state, self._detail = "stopped", ""
        self._operator = ""
        self._ring_watch: asyncio.Task | None = None
        self._dial_watch: asyncio.Task | None = None
        self._last_ring = 0.0
        self._clip = ""

    # ----- lifecycle -----------------------------------------------------------
    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            ser = await loop.run_in_executor(None, self.open_serial, self.cfg["port"], int(self.cfg.get("baud", 115200)))
        except Exception as e:  # noqa: BLE001
            self._set("failed", f"cannot open {self.cfg['port']}: {e}")
            return
        self.at = AtChannel(ser, loop, self._urc)
        try:
            for cmd in ["AT", "ATE0", "AT+CMEE=2", "AT+CLIP=1", "AT+CRC=1", "AT+COLP=0", *self.cfg.get("init", [])]:
                res, _ = await self.at.command(cmd)
                if cmd == "AT" and res != "OK":
                    raise OSError("modem did not answer AT")
            _, lines = await self.at.command("AT+COPS?")
            m = re.search(r'"([^"]+)"', " ".join(lines))
            self._operator = m.group(1) if m else ""
            self._set("ready", f"{self.cfg['port']}" + (f" · {self._operator}" if self._operator else ""))
        except (OSError, TimeoutError) as e:
            self._set("failed", str(e) or "modem timeout")

    async def stop(self) -> None:
        if self.leg and self.leg.state != "ended":
            await self.leg.hangup("line stopped")
        if self.at:
            self.at.close()
            self.at = None
        self._set("stopped", "")

    def _set(self, state: str, detail: str) -> None:
        self._state, self._detail = state, detail
        log.info("gsm modem: %s %s", state, detail)
        self._emit()

    def status(self) -> dict:
        return {"kind": self.kind, "label": self.label, "state": self._state, "detail": self._detail,
                "operator": self._operator}

    # ----- calls -----------------------------------------------------------------
    def _new_leg(self, direction: str, number: str) -> BufferedLeg:
        leg = BufferedLeg(direction, number, {"answer": self._answer, "hangup": self._hangup})
        self.leg = leg
        return leg

    async def dial(self, number: str) -> CallLeg:
        if not self.at or self._state != "ready":
            raise OSError("modem is not ready")
        if self.leg and self.leg.state != "ended":
            raise OSError("modem is busy")
        if not re.fullmatch(r"\+?[0-9*#]{3,20}", number):
            raise ValueError("invalid number for the modem")
        leg = self._new_leg("outbound", number)
        await self.at.send_raw(f"ATD{number};")
        self._dial_watch = asyncio.create_task(self._watch_dial(leg))
        return leg

    async def _watch_dial(self, leg: BufferedLeg) -> None:
        """Until answered: AT+CLCC once a second (stat 0 = active, 2/3 = dialling/alerting)."""
        seen = False
        started = time.monotonic()
        while leg.state in ("calling", "ringing") and self.at:
            await asyncio.sleep(1.0)
            if not seen and time.monotonic() - started > 10:
                await self._connected_or_end(leg, None)
                return
            try:
                res, lines = await self.at.command("AT+CLCC", 3)
            except TimeoutError:
                continue
            calls = [m for m in (_CLCC.search(x) for x in lines) if m]
            if not calls:
                if seen or res != "OK":
                    await self._connected_or_end(leg, None)
                continue
            seen = True
            stat = int(calls[0].group(3))
            if stat == 3:
                leg.state = "ringing"
            elif stat == 0:
                await self._connected_or_end(leg, True)

    async def _connected_or_end(self, leg: BufferedLeg, connected: bool | None) -> None:
        if connected and leg.state in ("calling", "ringing", "incoming"):
            for cmd in self.cfg.get("audio_on", []):
                with contextlib.suppress(Exception):
                    await self.at.command(cmd)
            self._start_audio(leg)
            leg.mark_active()
        elif connected is None and leg.state != "ended":
            self._stop_audio()
            leg.mark_ended("call ended" if leg.state == "active" else "no answer")

    def _start_audio(self, leg: BufferedLeg) -> None:
        try:
            if self.cfg.get("audio", "device") == "serial":
                self.audio = SerialVoiceAudio(leg, self.cfg.get("voice_port", ""), self.open_serial)
            else:
                self.audio = DeviceAudio(leg, self.cfg.get("input_device", ""), self.cfg.get("output_device", ""),
                                         int(self.cfg.get("sample_rate", 8000)))
            self.audio.start()
        except Exception as e:  # noqa: BLE001
            log.error("modem audio failed to start: %s", e)
            self.audio = None

    def _stop_audio(self) -> None:
        if self.audio:
            self.audio.stop()
            self.audio = None

    async def _answer(self, leg: BufferedLeg) -> None:
        res, _ = await self.at.command("ATA", 10)
        if res == "OK":
            await self._connected_or_end(leg, True)
        else:
            leg.mark_ended(f"answer failed: {res}")

    async def _hangup(self, leg: BufferedLeg) -> None:
        self._stop_audio()
        if self.at:
            with contextlib.suppress(Exception):
                res, _ = await self.at.command("AT+CHUP", 5)
                if res != "OK":
                    await self.at.command("ATH", 5)

    # ----- unsolicited results -----------------------------------------------------
    def _urc(self, line: str) -> None:
        leg = self.leg
        if line.startswith("__ERROR__"):
            self._set("failed", line[10:])
            if leg:
                self._stop_audio()
                leg.mark_ended("modem disconnected")
            return
        if line.startswith(("RING", "+CRING")):
            self._last_ring = time.monotonic()
            if leg is None or leg.state == "ended":
                leg = self._new_leg("inbound", self._clip)
                asyncio.get_running_loop().create_task(self._offer_incoming(leg))
                self._ring_watch = asyncio.get_running_loop().create_task(self._watch_ringing(leg))
            return
        m = _CLIP.search(line)
        if m:
            self._clip = m.group(1)
            if leg and leg.direction == "inbound" and leg.state == "incoming":
                leg.remote_number = self._clip
            return
        m = _DTMF.search(line)
        if m and leg and leg.state == "active":
            digit = m.group(1) or chr(int(m.group(2)))
            leg.dtmf.put_nowait(digit)
            return
        if line.startswith(("^CONN", "VOICE CALL: BEGIN", "+COLP")) and leg and leg.direction == "outbound":
            asyncio.get_running_loop().create_task(self._connected_or_end(leg, True))
            return
        if line.startswith(("ERROR", "+CME ERROR")) and leg and leg.state == "calling":
            leg.mark_ended(f"dial failed: {line}")
            return
        if line.startswith(("NO CARRIER", "^CEND", "VOICE CALL: END", "BUSY", "NO ANSWER", "MISSED_CALL")) and leg:
            reason = {"BUSY": "busy", "NO ANSWER": "no answer"}.get(line.split(":")[0], "remote hung up")
            if leg.state == "incoming":
                reason = "caller hung up before answer"
            self._stop_audio()
            leg.mark_ended(reason, 486 if line.startswith("BUSY") else 0)

    async def _offer_incoming(self, leg: BufferedLeg) -> None:
        for _ in range(15):  # +CLIP normally follows the first RING within ~1 s
            if leg.remote_number or leg.state != "incoming":
                break
            await asyncio.sleep(0.1)
            leg.remote_number = leg.remote_number or self._clip
        self._clip = ""
        if leg.state != "incoming":
            return
        if self.on_incoming is None:
            await leg.reject(480)
            return
        await self.on_incoming(leg)

    async def _watch_ringing(self, leg: BufferedLeg) -> None:
        while leg.state == "incoming":
            await asyncio.sleep(2.0)
            if time.monotonic() - self._last_ring > 8.0 and leg.state == "incoming":
                leg.mark_ended("caller hung up before answer")
