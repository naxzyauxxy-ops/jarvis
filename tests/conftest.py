import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


@pytest.fixture(autouse=True)
def jarvis_home(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    for var in ("ANTHROPIC_API_KEY", "JARVIS_MODEL", "JARVIS_PORT", "JARVIS_PUBLIC_URL", "JARVIS_NTFY_TOPIC"):
        monkeypatch.delenv(var, raising=False)
    os.makedirs(tmp_path / "home", exist_ok=True)
    return tmp_path / "home"


@pytest.fixture
def config():
    from jarvis.config import Config

    return Config()
