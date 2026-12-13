"""Rotating, size-capped logs (app log: 3 x 1 MB, audit log: 5 x 1 MB)."""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from . import paths

FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def setup(level: int = logging.INFO, name: str = "jarvis") -> None:
    root = logging.getLogger()
    if any(getattr(h, "_jarvis", False) for h in root.handlers):
        return
    root.setLevel(level)
    fh = RotatingFileHandler(paths.logs_dir() / f"{name}.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter(FORMAT))
    fh._jarvis = True  # type: ignore[attr-defined]
    root.addHandler(fh)
    if sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(logging.Formatter(FORMAT))
        sh._jarvis = True  # type: ignore[attr-defined]
        root.addHandler(sh)
    for noisy in ("aiohttp.access", "httpx", "httpcore", "anthropic", "PIL"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
