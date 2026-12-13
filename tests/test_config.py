import json

import pytest

from jarvis.config import Config


def test_defaults_and_generated_topic(config):
    assert config.get("model") == "claude-opus-5-5"
    assert config.get("server.port") == 8765
    topic = config.get("calls.ntfy_topic")
    assert topic.startswith("jarvis-") and len(topic) > 15
    assert Config().get("calls.ntfy_topic") == topic  # persisted


def test_env_override_not_persisted(monkeypatch, config):
    monkeypatch.setenv("JARVIS_PORT", "9999")
    c = Config()
    assert c.get("server.port") == 9999
    assert json.loads(c.path.read_text())["server"]["port"] == 8765


def test_update_coerces_and_rejects(config):
    config.update({"voice.idle_unload_s": "30", "calls.dnd": "true"})
    assert config.get("voice.idle_unload_s") == 30
    assert config.get("calls.dnd") is True
    with pytest.raises(PermissionError):
        config.update({"devices": []})
    with pytest.raises(KeyError):
        config.update({"voice.nonexistent": 1})


def test_secret_masked_and_protected(config):
    config.update({"anthropic_api_key": "sk-ant-secret-1234"})
    raw = json.loads(config.path.read_text())["anthropic_api_key"]
    assert raw != "sk-ant-secret-1234" and raw.startswith(("plain:", "dpapi:"))
    assert Config().get("anthropic_api_key") == "sk-ant-secret-1234"
    assert config.public_view()["anthropic_api_key"] == "•••• 1234"
    assert "devices" not in config.public_view()


def test_corrupt_config_recovers(config):
    config.path.write_text("{not json")
    c = Config()
    assert c.get("model") == "claude-opus-5-5"
