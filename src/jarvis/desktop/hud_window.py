"""The HUD window runs in its OWN short-lived process.

The daemon never imports pywebview/WebView2: opening the HUD spawns
`JARVIS.exe --hud`; closing the window ends that process and returns all
of its memory. If WebView2/pywebview is unavailable we fall back to an Edge
app window, then the default browser.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import webbrowser

from .. import paths

log = logging.getLogger(__name__)
_proc: subprocess.Popen | None = None


def launch(url: str) -> None:
    """Called in the daemon. Opens (or re-opens) the HUD window."""
    global _proc
    if _proc and _proc.poll() is None:
        _proc.terminate()  # bring a fresh window to the front
    env = {**os.environ, "JARVIS_HUD_URL": url}
    try:
        _proc = subprocess.Popen(paths.self_command("--hud"), env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=0x08000000 if sys.platform == "win32" else 0)
    except OSError as e:
        log.warning("could not spawn HUD process (%s); using browser", e)
        _fallback(url)


def _fallback(url: str) -> None:
    edge = shutil.which("msedge") or next((p for p in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe") if os.path.exists(p)), None)
    if edge:
        subprocess.Popen([edge, f"--app={url}", "--window-size=1440,900"])
    else:
        webbrowser.open(url)


def run_window() -> int:
    """Entry point of the `--hud` child process."""
    url = os.environ.get("JARVIS_HUD_URL", "")
    if not url:
        return 2
    try:
        import webview  # pywebview -> Edge WebView2 on Windows
    except Exception as e:  # noqa: BLE001
        log.warning("pywebview unavailable (%s)", e)
        _fallback(url)
        return 0
    try:
        webview.create_window("J.A.R.V.I.S.", url, width=1440, height=900, min_size=(380, 560),
                              background_color="#02060C", text_select=True)
        webview.start(gui="edgechromium" if sys.platform == "win32" else None, private_mode=False,
                      storage_path=str(paths.sub("webview")))
    except Exception as e:  # noqa: BLE001
        log.warning("webview failed (%s); falling back", e)
        _fallback(url)
    return 0
