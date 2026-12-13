"""Voice model downloads (first call only — never bundled into the .exe)."""

from __future__ import annotations

import logging
import os
import urllib.request
from collections.abc import Callable
from pathlib import Path

from .. import paths

log = logging.getLogger(__name__)

KOKORO_BASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
KOKORO_FILES = {"model": "kokoro-v1.0.int8.onnx", "voices": "voices-v1.0.bin"}
PIPER_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/"


def download(url: str, dest: Path, progress: Callable[[str, float], None] | None = None, label: str = "") -> Path:
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "jarvis-assistant"})
    with urllib.request.urlopen(req, timeout=60) as r, tmp.open("wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        last = -1.0
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if progress and total:
                frac = done / total
                if frac - last >= 0.02:
                    last = frac
                    progress(label or dest.name, frac)
    os.replace(tmp, dest)
    return dest


def kokoro_paths(progress=None) -> tuple[Path, Path]:
    d = paths.models_dir() / "kokoro"
    model = download(KOKORO_BASE + KOKORO_FILES["model"], d / KOKORO_FILES["model"], progress, "Kokoro voice model")
    voices = download(KOKORO_BASE + KOKORO_FILES["voices"], d / KOKORO_FILES["voices"], progress, "Kokoro voices")
    return model, voices


def piper_paths(voice: str, progress=None) -> tuple[Path, Path]:
    # voice like en_GB-alan-medium -> en_GB/alan/medium/en_GB-alan-medium.onnx
    locale, name, quality = voice.split("-", 2)
    rel = f"{locale}/{name}/{quality}/{voice}"
    d = paths.models_dir() / "piper"
    model = download(PIPER_BASE + rel + ".onnx", d / f"{voice}.onnx", progress, f"Piper {voice}")
    cfg = download(PIPER_BASE + rel + ".onnx.json", d / f"{voice}.onnx.json", progress, f"Piper {voice} config")
    return model, cfg
