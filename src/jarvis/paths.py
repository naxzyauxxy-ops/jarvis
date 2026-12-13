"""Filesystem locations. Everything the app writes lives under one data directory."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def data_dir() -> Path:
    override = os.environ.get("JARVIS_HOME")
    if override:
        base = Path(override)
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "JARVIS"
    else:
        base = Path.home() / ".jarvis"
    base.mkdir(parents=True, exist_ok=True)
    return base


def sub(name: str) -> Path:
    p = data_dir() / name
    p.mkdir(parents=True, exist_ok=True)
    return p


def logs_dir() -> Path:
    return sub("logs")


def models_dir() -> Path:
    return sub("models")


def cache_dir() -> Path:
    return sub("cache")


def phrase_cache_dir() -> Path:
    p = cache_dir() / "phrases"
    p.mkdir(parents=True, exist_ok=True)
    return p


def config_path() -> Path:
    return data_dir() / "config.json"


def web_dir() -> Path:
    """Static HUD assets (works from source and from a PyInstaller bundle)."""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "jarvis" / "web"
    return Path(__file__).resolve().parent / "web"


def self_command(*args: str) -> list[str]:
    """Command line that re-launches this application with extra arguments."""
    if is_frozen():
        return [sys.executable, *args]
    return [sys.executable, "-m", "jarvis", *args]
