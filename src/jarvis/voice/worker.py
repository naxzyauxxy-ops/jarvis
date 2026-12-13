"""Voice worker process: owns Whisper + TTS models while a call is active.

Spawned on demand by the daemon and terminated after an idle timeout, so
the daemon's own footprint carries zero speech-model memory. Exits by itself
the moment the daemon disappears (the IPC pipe closes).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import traceback


def thread_budget(requested: int = 0) -> int:
    if requested and requested > 0:
        return int(requested)
    try:
        import psutil

        phys = psutil.cpu_count(logical=False) or os.cpu_count() or 2
    except Exception:  # noqa: BLE001
        phys = os.cpu_count() or 2
    return max(1, min(4, phys // 2))


def main() -> int:
    from multiprocessing.connection import Client

    addr = os.environ["JARVIS_VOICE_ADDR"]
    key = bytes.fromhex(os.environ["JARVIS_VOICE_KEY"])
    voice_cfg = json.loads(os.environ.get("JARVIS_VOICE_CFG", "{}"))
    threads = thread_budget(int(voice_cfg.get("cpu_threads", 0) or 0))
    # Cap every math library BEFORE numpy / onnxruntime / ctranslate2 import.
    for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "CT2_INTER_THREADS"):
        os.environ[var] = str(threads)
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")

    from .. import logging_setup
    from ..system.memory import set_low_priority

    logging_setup.setup(name="voice-worker")
    log = logging.getLogger("jarvis.voice.worker")
    if voice_cfg.get("low_priority", True):
        set_low_priority()

    host, port = addr.rsplit(":", 1)
    conn = Client((host, int(port)), authkey=key)
    from .ipc import pack, unpack

    stt = None
    tts = None

    def send(header: dict, payload: bytes = b"") -> None:
        conn.send_bytes(pack(header, payload))

    def progress(label: str, frac: float) -> None:
        send({"event": "download", "label": label, "progress": round(frac, 3)})

    def ensure_stt():
        nonlocal stt
        if stt is None:
            from .stt import WhisperSTT

            send({"event": "status", "text": "Loading speech recognition"})
            stt = WhisperSTT(voice_cfg.get("stt_model", "base.en"), threads)
        return stt

    def ensure_tts():
        nonlocal tts
        if tts is None:
            from . import tts as tts_mod

            send({"event": "status", "text": "Loading voice synthesis"})
            tts = tts_mod.create(voice_cfg, threads, progress)
        return tts

    log.info("voice worker up (threads=%d)", threads)
    while True:
        try:
            msg = conn.recv_bytes()
        except (EOFError, OSError):
            break  # daemon went away
        header, payload = unpack(msg)
        op = header.get("op")
        rid = header.get("id")
        t0 = time.perf_counter()
        try:
            if op == "load":
                engine = ensure_tts().name
                ensure_stt()
                send({"id": rid, "ok": True, "tts": engine, "threads": threads,
                      "ms": int((time.perf_counter() - t0) * 1000)})
            elif op == "stt":
                text = ensure_stt().transcribe(payload)
                send({"id": rid, "ok": True, "text": text, "ms": int((time.perf_counter() - t0) * 1000)})
            elif op == "tts":
                pcm = ensure_tts().synth(header["text"])
                send({"id": rid, "ok": True, "rate": 24000, "ms": int((time.perf_counter() - t0) * 1000)}, pcm)
            elif op == "warm":
                from .phrase_cache import write_wav

                made = 0
                for text, path in header.get("items", []):
                    if not os.path.exists(path):
                        write_wav(__import__("pathlib").Path(path), ensure_tts().synth(text))
                        made += 1
                send({"id": rid, "ok": True, "made": made})
            elif op == "ping":
                send({"id": rid, "ok": True})
            elif op == "shutdown":
                send({"id": rid, "ok": True})
                break
            else:
                send({"id": rid, "ok": False, "error": f"unknown op {op}"})
        except Exception as e:  # noqa: BLE001 - report and keep serving
            log.error("op %s failed: %s", op, traceback.format_exc())
            try:
                send({"id": rid, "ok": False, "error": str(e)})
            except OSError:
                break
    try:
        conn.close()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
