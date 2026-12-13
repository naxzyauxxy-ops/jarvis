"""Daemon-side handle on the voice worker: lazy spawn, refcounted use, idle unload.

* No speech model is ever loaded in the daemon process itself.
* The worker is spawned when a call connects / push-to-talk starts.
* When the last user releases it, a timer (voice.idle_unload_s, default 60 s)
  terminates the worker — the OS reclaims 100% of its memory.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from multiprocessing.connection import Listener

from .. import paths
from ..system.memory import trim
from . import phrase_cache
from .ipc import pack, unpack

log = logging.getLogger(__name__)
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


class VoiceUnavailable(Exception):
    pass


class VoiceEngine:
    def __init__(self, config, bus):
        self.config = config
        self.bus = bus
        self.state = "offline"  # offline | starting | ready | error
        self.tts_engine = ""
        self.last_error = ""
        self._proc: subprocess.Popen | None = None
        self._conn = None
        self._users = 0
        self._unload_handle: asyncio.TimerHandle | None = None
        self._start_lock = asyncio.Lock()
        self._req_lock = asyncio.Lock()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-ipc")
        self._rid = 0
        self.started_at = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None

    # ----- lifecycle -------------------------------------------------
    async def acquire(self) -> None:
        self._users += 1
        if self._unload_handle:
            self._unload_handle.cancel()
            self._unload_handle = None
        try:
            await self._ensure()
        except Exception:
            self.release()
            raise

    def release(self) -> None:
        self._users = max(0, self._users - 1)
        if self._users == 0 and self._proc:
            delay = max(5, int(self.config.get("voice.idle_unload_s", 60)))
            loop = asyncio.get_running_loop()
            if self._unload_handle:
                self._unload_handle.cancel()
            self._unload_handle = loop.call_later(delay, lambda: asyncio.ensure_future(self._idle_unload()))

    async def _idle_unload(self) -> None:
        if self._users == 0:
            # Use the warm models one last time to fill the phrase cache, then free everything.
            try:
                await self.warm_phrases()
            except Exception:  # noqa: BLE001
                pass
            if self._users == 0:
                await self.shutdown()

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and self._conn is not None

    async def _ensure(self) -> None:
        async with self._start_lock:
            if self.alive:
                return
            await self._spawn()

    async def _spawn(self) -> None:
        self.state = "starting"
        self.bus.publish("voice_state", state="starting")
        key = secrets.token_bytes(32)
        listener = Listener(("127.0.0.1", 0), authkey=key)
        host, port = listener.address
        voice_cfg = self.config.get("voice", {})
        env = {**os.environ, "JARVIS_VOICE_ADDR": f"{host}:{port}", "JARVIS_VOICE_KEY": key.hex(),
               "JARVIS_VOICE_CFG": json.dumps(voice_cfg)}
        self._proc = subprocess.Popen(paths.self_command("--voice-worker"), env=env,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      creationflags=CREATE_NO_WINDOW)
        loop = asyncio.get_running_loop()
        accept = loop.run_in_executor(None, listener.accept)
        try:
            deadline = time.monotonic() + 90
            while not accept.done():
                if self._proc.poll() is not None:
                    raise VoiceUnavailable(f"voice worker exited during start (code {self._proc.returncode})")
                if time.monotonic() > deadline:
                    raise VoiceUnavailable("voice worker did not connect in time")
                await asyncio.sleep(0.1)
            self._conn = accept.result()
        except Exception as e:
            self.state = "error"
            self.last_error = str(e)
            self.bus.publish("voice_state", state="error", error=str(e))
            self._kill()
            raise
        finally:
            listener.close()
        self.started_at = time.time()
        try:
            hdr, _ = await self._request({"op": "load"}, timeout=900)  # first run downloads models
        except Exception as e:
            self.state = "error"
            self.last_error = str(e)
            self.bus.publish("voice_state", state="error", error=str(e))
            self._kill()
            raise VoiceUnavailable(str(e)) from e
        self.tts_engine = hdr.get("tts", "")
        self.state = "ready"
        self.bus.publish("voice_state", state="ready", engine=self.tts_engine, threads=hdr.get("threads"),
                         load_ms=hdr.get("ms"))
        log.info("voice worker ready: tts=%s threads=%s load=%sms", self.tts_engine, hdr.get("threads"), hdr.get("ms"))

    def _kill(self) -> None:
        if self._conn:
            try:
                self._conn.close()
            except OSError:
                pass
        self._conn = None
        if self._proc and self._proc.poll() is None:
            self._proc.kill()
        self._proc = None

    async def shutdown(self) -> None:
        if self._unload_handle:
            self._unload_handle.cancel()
            self._unload_handle = None
        if self.alive:
            try:
                await self._request({"op": "shutdown"}, timeout=3)
            except Exception:  # noqa: BLE001
                pass
            if self._proc:
                try:
                    await asyncio.wait_for(asyncio.to_thread(self._proc.wait), 3)
                except TimeoutError:
                    pass
        self._kill()
        if self.state != "offline":
            self.state = "offline"
            self.bus.publish("voice_state", state="offline")
            log.info("voice worker unloaded — speech models freed")
        trim()

    # ----- requests ----------------------------------------------------
    def _roundtrip(self, frame: bytes, rid: int, timeout: float) -> tuple[dict, bytes]:
        conn = self._conn
        if conn is None:
            raise VoiceUnavailable("voice worker not running")
        conn.send_bytes(frame)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("voice worker timed out")
            if not conn.poll(min(remaining, 0.5)):
                if self._proc is None or self._proc.poll() is not None:
                    raise VoiceUnavailable("voice worker died")
                continue
            hdr, payload = unpack(conn.recv_bytes())
            if "event" in hdr:
                name = "voice_" + hdr.pop("event")
                self._loop.call_soon_threadsafe(functools.partial(self.bus.publish, name, **hdr))
                continue
            if hdr.get("id") == rid:
                return hdr, payload

    async def _request(self, header: dict, payload: bytes = b"", timeout: float = 60) -> tuple[dict, bytes]:
        async with self._req_lock:
            self._rid += 1
            rid = self._rid
            frame = pack({**header, "id": rid}, payload)
            loop = self._loop = asyncio.get_running_loop()
            try:
                hdr, data = await loop.run_in_executor(self._pool, self._roundtrip, frame, rid, timeout)
            except (EOFError, OSError, VoiceUnavailable) as e:
                self._kill()
                self.state = "offline"
                self.bus.publish("voice_state", state="offline", error=str(e))
                raise VoiceUnavailable(str(e)) from e
            if not hdr.get("ok"):
                raise RuntimeError(hdr.get("error", "voice worker error"))
            return hdr, data

    async def transcribe(self, pcm16k: bytes) -> str:
        hdr, _ = await self._request({"op": "stt"}, pcm16k, timeout=60)
        return hdr.get("text", "")

    async def synthesize(self, text: str) -> bytes:
        sig = phrase_cache.voice_signature(self.config)
        cached = phrase_cache.lookup(text, sig)
        if cached:
            return phrase_cache.read_pcm(cached)
        _, pcm = await self._request({"op": "tts", "text": text}, timeout=60)
        return pcm

    async def warm_phrases(self) -> int:
        if not self.alive:
            return 0
        items = phrase_cache.missing_phrases(self.config)
        if not items:
            return 0
        hdr, _ = await self._request({"op": "warm", "items": items}, timeout=300)
        return int(hdr.get("made", 0))

    def snapshot(self) -> dict:
        rss = None
        if self.alive:
            try:
                import psutil

                rss = psutil.Process(self._proc.pid).memory_info().rss  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                rss = None
        return {"state": self.state, "engine": self.tts_engine, "users": self._users, "worker_rss": rss,
                "error": self.last_error}
