"""System telemetry. Sampled ONLY while a visible HUD client asks for it."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import urllib.request
from typing import Any

import psutil

log = logging.getLogger(__name__)


class GpuProbe:
    """NVIDIA via NVML (no subprocess spawning). Silently absent on other GPUs."""

    def __init__(self):
        self._nvml = None
        self._handles: list = []
        self._tried = False

    def _init(self) -> None:
        self._tried = True
        try:
            import pynvml  # nvidia-ml-py

            pynvml.nvmlInit()
            self._nvml = pynvml
            self._handles = [pynvml.nvmlDeviceGetHandleByIndex(i) for i in range(pynvml.nvmlDeviceGetCount())]
        except Exception:  # noqa: BLE001 - no NVIDIA driver is normal
            self._nvml = None

    def sample(self) -> list[dict[str, Any]]:
        if not self._tried:
            self._init()
        if not self._nvml:
            return []
        out = []
        nv = self._nvml
        for h in self._handles:
            try:
                util = nv.nvmlDeviceGetUtilizationRates(h)
                mem = nv.nvmlDeviceGetMemoryInfo(h)
                name = nv.nvmlDeviceGetName(h)
                out.append({
                    "name": name.decode() if isinstance(name, bytes) else name,
                    "util": util.gpu,
                    "mem_used": mem.used,
                    "mem_total": mem.total,
                    "temp": nv.nvmlDeviceGetTemperature(h, 0),
                })
            except Exception:  # noqa: BLE001
                continue
        return out

    def close(self) -> None:
        if self._nvml:
            try:
                self._nvml.nvmlShutdown()
            except Exception:  # noqa: BLE001
                pass
        self._nvml = None
        self._tried = False


class Telemetry:
    def __init__(self, bus, config, extra_fn=None):
        self.bus = bus
        self.config = config
        self.extra_fn = extra_fn  # returns dict merged into each sample (tasks, voice state…)
        self.gpu = GpuProbe()
        self._subscribers: set[object] = set()
        self._task: asyncio.Task | None = None
        self._last_net = None
        self._proc = psutil.Process(os.getpid())
        self._lhm_fail_until = 0.0

    def subscribe(self, key: object) -> None:
        self._subscribers.add(key)
        if not self._task or self._task.done():
            psutil.cpu_percent(None)  # prime
            self._last_net = None
            self._task = asyncio.create_task(self._run())

    def unsubscribe(self, key: object) -> None:
        self._subscribers.discard(key)

    async def _run(self) -> None:
        interval = max(0.75, float(self.config.get("telemetry.interval_s", 1.5)))
        try:
            while self._subscribers:
                sample = await asyncio.to_thread(self.sample)
                if self.extra_fn:
                    sample.update(self.extra_fn())
                self.bus.publish("telemetry", **sample)
                await asyncio.sleep(interval)
        finally:
            self.gpu.close()  # release NVML when nobody is watching

    def sample(self) -> dict[str, Any]:
        now = time.monotonic()
        vm = psutil.virtual_memory()
        net = psutil.net_io_counters()
        up = down = 0.0
        if self._last_net:
            t0, n0 = self._last_net
            dt = max(1e-3, now - t0)
            up = (net.bytes_sent - n0.bytes_sent) / dt
            down = (net.bytes_recv - n0.bytes_recv) / dt
        self._last_net = (now, net)
        try:
            disk = psutil.disk_usage(os.path.abspath(os.sep))
            disk_pct = disk.percent
        except OSError:
            disk_pct = None
        battery = None
        try:
            b = psutil.sensors_battery()
            if b:
                battery = {"percent": b.percent, "plugged": b.power_plugged}
        except (AttributeError, NotImplementedError):
            pass
        cpu_temp = self._cpu_temp()
        return {
            "cpu": psutil.cpu_percent(None),
            "cpu_per_core": psutil.cpu_percent(None, percpu=True),
            "ram_used": vm.used,
            "ram_total": vm.total,
            "ram_pct": vm.percent,
            "net_up": up,
            "net_down": down,
            "disk_pct": disk_pct,
            "battery": battery,
            "cpu_temp": cpu_temp,
            "gpus": self.gpu.sample(),
            "daemon_rss": self._proc.memory_info().rss,
            "daemon_cpu": self._proc.cpu_percent(None),
        }

    def _cpu_temp(self) -> float | None:
        try:
            temps = psutil.sensors_temperatures()  # Linux/BSD only
            for key in ("coretemp", "k10temp", "cpu_thermal", "acpitz"):
                if temps.get(key):
                    return temps[key][0].current
        except (AttributeError, OSError):
            pass
        url = self.config.get("telemetry.lhm_url")  # LibreHardwareMonitor web server, e.g. http://localhost:8085/data.json
        if not url or time.monotonic() < self._lhm_fail_until:
            return None
        try:
            with urllib.request.urlopen(url, timeout=0.5) as r:
                data = json.loads(r.read())
            return _find_lhm_cpu_temp(data)
        except Exception:  # noqa: BLE001
            self._lhm_fail_until = time.monotonic() + 60
            return None


def _find_lhm_cpu_temp(node: dict) -> float | None:
    stack = [(node, False)]
    while stack:
        n, in_cpu = stack.pop()
        text = str(n.get("Text", ""))
        in_cpu = in_cpu or any(k in text for k in ("Intel", "AMD Ryzen", "CPU"))
        if in_cpu and text in ("CPU Package", "Core (Tctl/Tdie)", "CPU Total") and "°C" in str(n.get("Value", "")):
            try:
                return float(str(n["Value"]).split()[0].replace(",", "."))
            except (ValueError, IndexError):
                pass
        for c in n.get("Children", []):
            stack.append((c, in_cpu))
    return None
