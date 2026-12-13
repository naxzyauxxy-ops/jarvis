"""Entry point.

  JARVIS.exe                 start the tray daemon (opens the HUD on first run)
  JARVIS.exe --minimized     start silently in the tray (used by autostart)
  JARVIS.exe --hud           internal: HUD window process
  JARVIS.exe --voice-worker  internal: speech model process
  JARVIS.exe --selftest      verify the bundle can import everything, then exit
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
import urllib.request

from . import __version__, logging_setup, paths

log = logging.getLogger("jarvis")


def _existing_instance(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.5) as r:
            if json.loads(r.read()).get("name") != "JARVIS":
                return False
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/instance/show", method="POST",
                                     headers={"X-Jarvis-Instance": "1"}, data=b"")
        urllib.request.urlopen(req, timeout=3).read()
        return True
    except Exception:  # noqa: BLE001
        return False


async def _daemon(args) -> int:
    from .app import Jarvis
    from .desktop import hud_window
    from .desktop.tray import Tray

    core = Jarvis()
    core.hud_launcher = hud_window.launch
    try:
        await core.start()
    except OSError as e:
        log.error("cannot bind 127.0.0.1:%s — %s", core.port, e)
        return 1
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    tray = None
    if not args.no_tray:
        tray = Tray(core, loop, stop.set)
        if not tray.start():
            tray = None
    if sys.platform != "win32":
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                pass

    async def watch_bus():
        q = core.bus.subscribe(maxsize=100)
        while True:
            ev = await q.get()
            if not tray:
                continue
            if ev["type"] == "flags":
                tray.refresh()
            elif ev["type"] == "task_update" and ev["task"]["status"] in ("succeeded", "failed"):
                tray.notify("J.A.R.V.I.S.", f"{ev['task']['title']}: {ev['task']['status']}")
            elif ev["type"] == "approval_request":
                tray.notify("J.A.R.V.I.S. needs approval", ev["summary"][:200])

    watcher = asyncio.create_task(watch_bus())
    wake = None
    if core.config.get("voice.wakeword_enabled"):
        from .voice.wakeword import WakeWordService

        def on_wake():
            if core.active_call is None and core.hud_launcher:
                core.hud_launcher(core.local_url + "&autocall=1")

        wake = WakeWordService(core.config, on_wake)
        await wake.start()

    if not args.minimized or not core.config.get("setup_complete"):
        if not args.headless:
            core.open_hud()
    print(f"J.A.R.V.I.S. {__version__} online — HUD: {core.local_url}", file=sys.stderr) if sys.stderr else None
    try:
        await stop.wait()
    finally:
        watcher.cancel()
        if wake:
            wake.stop()
        await core.stop()
        if tray and tray.icon:
            tray.icon.stop()
    return 0


def selftest() -> int:
    """Import every module the bundle needs (including lazily-imported ones) to catch packaging gaps."""
    import importlib

    mods = ["jarvis.app", "jarvis.voice.worker", "jarvis.voice.stt", "jarvis.voice.tts", "jarvis.voice.session",
            "jarvis.desktop.tray", "jarvis.desktop.hud_window", "jarvis.comms.phone", "jarvis.comms.lines.sip_trunk",
            "jarvis.comms.lines.gsm_modem", "jarvis.comms.lines.bluetooth_hfp", "serial", "sounddevice", "anthropic", "aiohttp", "psutil", "PIL",
            "numpy", "onnxruntime", "ctranslate2", "faster_whisper", "kokoro_onnx"]
    if sys.platform == "win32":
        mods += ["pystray", "webview", "winsound"]
    results, failed = [], 0
    for m in mods:
        try:
            importlib.import_module(m)
            results.append(f"ok   {m}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            results.append(f"FAIL {m}: {e!r}")
    web = paths.web_dir()
    for f in ("index.html", "comms.html", "sw.js", "manifest.webmanifest", "js/hud.js"):
        ok = (web / f).exists()
        failed += 0 if ok else 1
        results.append(f"{'ok  ' if ok else 'FAIL'} web/{f}")
    report = "\n".join(results)
    (paths.data_dir() / "selftest.txt").write_text(report, "utf-8")
    if sys.stdout:
        print(report)
    return 1 if failed else 0


def main() -> int:
    p = argparse.ArgumentParser(prog="jarvis", description="J.A.R.V.I.S. desktop assistant")
    p.add_argument("--hud", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--voice-worker", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--wakeword-worker", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--minimized", action="store_true", help="start in the tray without opening the HUD")
    p.add_argument("--headless", action="store_true", help="never open a window (server + tray only)")
    p.add_argument("--no-tray", action="store_true", help="run without a tray icon")
    p.add_argument("--selftest", action="store_true", help="check the installation and exit")
    p.add_argument("--version", action="version", version=__version__)
    args, _ = p.parse_known_args()

    if args.voice_worker:
        from .voice.worker import main as worker_main

        return worker_main()
    if args.wakeword_worker:
        logging_setup.setup(name="wakeword")
        from .voice.wakeword import worker_main

        return worker_main()
    if args.hud:
        logging_setup.setup(name="hud")
        from .desktop.hud_window import run_window

        return run_window()
    if args.selftest:
        return selftest()

    logging_setup.setup()
    from .config import Config

    if _existing_instance(int(Config().get("server.port", 8765))):
        log.info("J.A.R.V.I.S. is already running — opened its HUD instead.")
        return 0
    try:
        return asyncio.run(_daemon(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
