"""Sound-card bridge for hardware carriers: Windows Bluetooth Hands-Free endpoints or a
USB modem's audio interface. Opens raw 8/16 kHz int16 streams only for the duration
of a call; sounddevice (PortAudio) is imported lazily so it costs nothing when idle.
"""

from __future__ import annotations

import asyncio
import logging

from ..sip import g711

log = logging.getLogger(__name__)


def list_devices() -> list[dict]:
    try:
        import sounddevice as sd
    except Exception as e:  # noqa: BLE001
        return [{"error": f"sounddevice not available: {e}"}]
    out = []
    for i, d in enumerate(sd.query_devices()):
        out.append({"index": i, "name": d["name"], "inputs": d["max_input_channels"],
                    "outputs": d["max_output_channels"], "rate": d["default_samplerate"]})
    return out


def _find(sd, name: str, kind: str):
    if name == "" or name is None:
        return None  # system default
    if str(name).isdigit():
        return int(name)
    key = "max_input_channels" if kind == "input" else "max_output_channels"
    for i, d in enumerate(sd.query_devices()):
        if name.lower() in d["name"].lower() and d[key] > 0:
            return i
    raise OSError(f"no {kind} audio device matching '{name}'")


class DeviceAudio:
    """Caller audio in from `input_device`, Jarvis audio out to `output_device`."""

    def __init__(self, leg, input_device: str, output_device: str, rate: int = 8000):
        self.leg = leg
        self.input_device, self.output_device = input_device, output_device
        self.rate = rate if rate in (8000, 16000) else 8000
        self._streams: list = []

    def start(self) -> None:
        import sounddevice as sd

        loop = asyncio.get_running_loop()
        block = self.rate // 50  # 20 ms
        wide = self.rate == 16000

        def on_input(indata, frames, t, status):  # PortAudio thread
            pcm = bytes(indata)
            if wide:
                pcm = g711.down_16k_to_8k(pcm)
            loop.call_soon_threadsafe(self.leg.deliver, pcm)

        def on_output(outdata, frames, t, status):
            need = frames * 2
            if wide:
                outdata[:] = g711.up_8k_to_16k(self.leg.pull(need // 2))[:need]
            else:
                outdata[:] = self.leg.pull(need)

        ins = sd.RawInputStream(samplerate=self.rate, blocksize=block, channels=1, dtype="int16",
                                device=_find(sd, self.input_device, "input"), callback=on_input)
        outs = sd.RawOutputStream(samplerate=self.rate, blocksize=block, channels=1, dtype="int16",
                                  device=_find(sd, self.output_device, "output"), callback=on_output)
        ins.start()
        outs.start()
        self._streams = [ins, outs]
        log.info("device audio started (%s / %s @ %d Hz)", self.input_device, self.output_device, self.rate)

    def stop(self) -> None:
        for s in self._streams:
            try:
                s.stop()
                s.close()
            except Exception:  # noqa: BLE001
                pass
        self._streams = []
