"""Append-only audit trail (JSON lines) of every remote command, tool run and voice session."""

from __future__ import annotations

import json
import logging
import time
from logging.handlers import RotatingFileHandler
from typing import Any

from . import paths

_logger = logging.getLogger("jarvis.audit.file")
_logger.propagate = False
_ready = False


def _ensure() -> None:
    global _ready
    if _ready:
        return
    h = RotatingFileHandler(paths.logs_dir() / "audit.jsonl", maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(message)s"))
    _logger.addHandler(h)
    _logger.setLevel(logging.INFO)
    _ready = True


def record(action: str, actor: str, **details: Any) -> dict[str, Any]:
    _ensure()
    entry = {"ts": round(time.time(), 3), "action": action, "actor": actor}
    for k, v in details.items():
        if isinstance(v, str) and len(v) > 2000:
            v = v[:2000] + "…"
        entry[k] = v
    _logger.info(json.dumps(entry, default=str))
    return entry


def tail(n: int = 100) -> list[dict[str, Any]]:
    path = paths.logs_dir() / "audit.jsonl"
    if not path.exists():
        return []
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256_000))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-n:]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
