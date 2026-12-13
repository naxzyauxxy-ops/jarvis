"""Optional hands-free wake word ("Hey Jarvis") in its own low-priority process.

Off by default: always-on microphone inference costs a little CPU (~1-3% of
one core with openWakeWord's ONNX models), which conflicts with the near-zero
idle target. Enable it in Settings -> Voice if you want it.
Requires the optional extras: pip install openwakeword sounddevice
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import subprocess
import sys
from multiprocessing.connection import Listener

from .. import paths

log = logging.getLogger(__name__)


def worker_main() -> int:
    from multiprocessing.connection import Client

    os.environ["OMP_NUM_THREADS"] = "1"
    from ..system.memory import set_low_priority

    set_low_priority()
    host, port = os.environ["JARVIS_WW_ADDR"].rsplit(":", 1)
    conn = Client((host, int(port)), authkey=bytes.fromhex(os.environ["JARVIS_WW_KEY"]))
    threshold = float(os.environ.get("JARVIS_WW_THRESHOLD", "0.55"))
    import numpy as np
    import sounddevice as sd
    from openwakeword.model import Model

    model = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
    cooldown = 0
    with sd.InputStream(samplerate=16000, channels=1, dtype="int16", blocksize=1280) as stream:
        while True:
            if conn.poll():
                try:
                    if conn.recv() == "stop":
                        return 0
                except EOFError:
                    return 0
            frame, _ = stream.read(1280)  # 80 ms
            scores = model.predict(np.squeeze(frame))
            cooldown = max(0, cooldown - 1)
            if cooldown == 0 and max(scores.values(), default=0) >= threshold:
                cooldown = 25  # ~2 s
                try:
                    conn.send("wake")
                except (OSError, EOFError):
                    return 0


class WakeWordService:
    def __init__(self, config, on_wake):
        self.config = config
        self.on_wake = on_wake
        self.proc: subprocess.Popen | None = None
        self.task: asyncio.Task | None = None

    async def start(self) -> None:
        key = secrets.token_bytes(32)
        listener = Listener(("127.0.0.1", 0), authkey=key)
        host, port = listener.address
        env = {**os.environ, "JARVIS_WW_ADDR": f"{host}:{port}", "JARVIS_WW_KEY": key.hex(),
               "JARVIS_WW_THRESHOLD": str(self.config.get("voice.wakeword_threshold", 0.55))}
        self.proc = subprocess.Popen(paths.self_command("--wakeword-worker"), env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     creationflags=0x08000000 if sys.platform == "win32" else 0)
        loop = asyncio.get_running_loop()
        try:
            conn = await asyncio.wait_for(loop.run_in_executor(None, listener.accept), 60)
        except TimeoutError:
            log.warning("wake word worker failed to start (are openwakeword + sounddevice installed?)")
            self.stop()
            return
        finally:
            listener.close()
        self.task = asyncio.create_task(self._pump(conn))
        log.info("wake word listener active")

    async def _pump(self, conn) -> None:
        loop = asyncio.get_running_loop()
        while self.proc and self.proc.poll() is None:
            try:
                ready = await loop.run_in_executor(None, conn.poll, 1.0)
                if ready and conn.recv() == "wake":
                    self.on_wake()
            except (EOFError, OSError):
                break

    def stop(self) -> None:
        if self.task:
            self.task.cancel()
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
        self.proc = None
