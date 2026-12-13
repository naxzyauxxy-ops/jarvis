"""Persistent configuration.

Stored as JSON in the data directory. Secrets (API key, ntfy token) are stored
DPAPI-protected on Windows. Environment variables (see .env.example) override
stored values at load time without being written back.
"""

from __future__ import annotations

import copy
import json
import os
import secrets
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import paths, secretstore

SECRET_KEYS = {"anthropic_api_key", "calls.ntfy_token", "telephony.sip.password", "telephony.pin"}

DEFAULTS: dict[str, Any] = {
    "setup_complete": False,
    "anthropic_api_key": "",
    "model": "claude-opus-5-5",
    "effort": "medium",          # HUD/text conversations
    "voice_effort": "low",        # spoken replies favour latency
    "use_refusal_fallbacks": True,
    "user_title": "sir",
    "server": {"port": 8765},
    "remote": {
        "public_url": "",          # e.g. https://my-pc.tail1234.ts.net
        "paused": False,
        "max_tier": "standard",    # ceiling for paired remote devices
        "remote_can_approve_elevated": False,
        "serve_off_on_kill": True,
    },
    "permissions": {
        "max_tier": "standard",    # read_only | standard | elevated
        "approve_elevated": True,  # elevated actions always need a human "yes"
        "allowed_roots": [],       # extra folders Jarvis may touch (home subfolders added automatically)
        "approval_timeout_s": 120,
    },
    "apps": {},                    # alias -> path, e.g. {"spotify": "C:/.../Spotify.exe"}
    "routines": {},                # name -> PowerShell command you pre-authorise
    "claude_code": {
        "enabled": True,
        "cli_path": "",            # blank = find `claude` on PATH
        "workspace": "",
        "permission_mode": "acceptEdits",
        "allowed_tools": ["Read", "Edit", "Write", "Glob", "Grep", "Bash(git *)", "Bash(npm *)",
                          "Bash(python *)", "Bash(pytest *)"],
        "model": "",
        "max_budget_usd": 5.0,
        "timeout_min": 45,
        "max_concurrent": 2,
        "use_api_key": False,      # False: use the CLI's own Claude login
    },
    "voice": {
        "stt_model": "base.en",
        "tts_engine": "kokoro",    # kokoro | piper | sapi
        "kokoro_voice": "bm_george",
        "kokoro_lang": "en-gb",
        "piper_voice": "en_GB-alan-medium",
        "speed": 1.0,
        "cpu_threads": 0,          # 0 = auto (half the physical cores, max 4)
        "idle_unload_s": 60,
        "low_priority": True,
        "vad_silence_ms": 700,
        "wakeword_enabled": False,
        "wakeword_threshold": 0.55,
    },
    "calls": {
        "ntfy_server": "https://ntfy.sh",
        "ntfy_topic": "",
        "ntfy_token": "",
        "include_details": False,  # keep task details out of the push payload
        "dnd": False,
        "quiet_hours_enabled": True,
        "quiet_start": "23:00",
        "quiet_end": "07:00",
        "failures_bypass_quiet_hours": False,
        "cooldown_s": 300,
        "max_per_hour": 6,
        "ring_timeout_s": 60,
        "call_on_task_complete": True,
        "call_on_task_failed": True,
        "call_on_schedule": True,
    },
    "telephony": {
        "enabled": False,
        "transport": "sip",            # sip | bluetooth_hfp | gsm_modem
        "my_number": "",               # your cell in E.164, e.g. +15551234567 (the ONLY number Jarvis dials)
        "dial_template": "{e164}",     # how the carrier wants it: {e164} (+1555…) or {digits} (1555…)
        "route": "phone",              # alerts: phone (falls back to app) | app | both
        "allow_inbound": True,
        "allowed_callers": [],         # empty = only my_number; "*" = anyone (still needs the PIN)
        "pin": "",                     # keypad access code for inbound calls (stored encrypted)
        "pin_on_outbound": False,
        "max_tier": "standard",        # ceiling for phone sessions (read_only without a PIN)
        "can_approve_elevated": False,
        "answer_delay_s": 1.0,
        "max_call_minutes": 30,
        "barge_in_boost": 2.5,         # louder speech needed to interrupt Jarvis on a phone line
        "sip": {
            "server": "",              # e.g. sip.telnyx.com, newyork1.voip.ms, sip.zadarma.com
            "port": 0,                 # 0 = 5060 (udp/tcp) / 5061 (tls)
            "transport": "udp",        # udp | tcp | tls
            "username": "",
            "password": "",
            "auth_username": "",
            "domain": "",
            "from_user": "",           # caller-ID user if your trunk wants your number here
            "display_name": "J.A.R.V.I.S.",
            "register": True,
            "expires": 300,
            "codecs": ["pcmu", "pcma"],
            "rtp_port_min": 10000,
            "rtp_port_max": 20000,
            "local_port": 0,
            "keepalive_s": 25,
            "trusted_ips": [],
            "public_ip": "",
            "tls_verify": True,
        },
        "hfp": {                       # spare Android phone: Bluetooth audio + adb control
            "adb_path": "",
            "serial": "",
            "input_device": "Hands-Free",
            "output_device": "Hands-Free",
            "sample_rate": 8000,
        },
        "gsm": {                       # USB 3G/4G voice modem
            "port": "",                # control port, e.g. COM5
            "baud": 115200,
            "audio": "device",         # device (USB sound interface) | serial (Huawei voice port)
            "voice_port": "",
            "input_device": "",
            "output_device": "",
            "sample_rate": 8000,
            "init": [],
            "audio_on": [],
        },
    },
    "telemetry": {"interval_s": 1.5, "lhm_url": ""},
    "autostart": False,
    "schedules": [],
    "devices": [],                 # paired remote devices (token hashes only)
}

ENV_MAP = {
    "ANTHROPIC_API_KEY": "anthropic_api_key",
    "JARVIS_MODEL": "model",
    "JARVIS_PORT": "server.port",
    "JARVIS_CLAUDE_CODE_WORKSPACE": "claude_code.workspace",
    "JARVIS_NTFY_TOPIC": "calls.ntfy_topic",
    "JARVIS_NTFY_SERVER": "calls.ntfy_server",
    "JARVIS_NTFY_TOKEN": "calls.ntfy_token",
    "JARVIS_PUBLIC_URL": "remote.public_url",
    "JARVIS_MY_NUMBER": "telephony.my_number",
    "JARVIS_SIP_SERVER": "telephony.sip.server",
    "JARVIS_SIP_USERNAME": "telephony.sip.username",
    "JARVIS_SIP_PASSWORD": "telephony.sip.password",
}

# Keys the HUD may change through the settings API.
EDITABLE_PREFIXES = (
    "anthropic_api_key", "model", "effort", "voice_effort", "use_refusal_fallbacks", "user_title",
    "remote.public_url", "remote.max_tier", "remote.remote_can_approve_elevated", "remote.serve_off_on_kill",
    "permissions.", "apps", "routines", "claude_code.", "voice.", "calls.", "telephony.", "telemetry.", "autostart",
    "setup_complete",
)


def _get(d: dict, dotted: str) -> Any:
    cur: Any = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise KeyError(dotted)
        cur = cur[part]
    return cur


def _set(d: dict, dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    cur = d
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _coerce(default: Any, value: Any) -> Any:
    if default is None:
        return value
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)
    if isinstance(default, int) and not isinstance(default, bool):
        return int(value)
    if isinstance(default, float):
        return float(value)
    if isinstance(default, str):
        return str(value)
    if isinstance(default, list):
        if not isinstance(value, list):
            raise ValueError("expected a list")
        return value
    if isinstance(default, dict):
        if not isinstance(value, dict):
            raise ValueError("expected an object")
        return value
    return value


class Config:
    def __init__(self, path: Path | None = None):
        self.path = path or paths.config_path()
        self._lock = threading.RLock()
        self._data: dict[str, Any] = copy.deepcopy(DEFAULTS)
        self._env_overrides: dict[str, Any] = {}
        self._listeners: list[Callable[[set[str]], None]] = []
        self.load()

    # ----- persistence -------------------------------------------------
    def load(self) -> None:
        with self._lock:
            stored: dict[str, Any] = {}
            if self.path.exists():
                try:
                    stored = json.loads(self.path.read_text("utf-8"))
                except (OSError, json.JSONDecodeError):
                    backup = self.path.with_suffix(".corrupt.json")
                    try:
                        self.path.replace(backup)
                    except OSError:
                        pass
                    stored = {}
            data = _merge(DEFAULTS, stored)
            for key in SECRET_KEYS:
                try:
                    _set(data, key, secretstore.unprotect(_get(data, key)))
                except KeyError:
                    pass
            self._data = data
            changed = False
            if not self._data["calls"]["ntfy_topic"]:
                self._data["calls"]["ntfy_topic"] = "jarvis-" + secrets.token_urlsafe(12).replace("_", "x").replace("-", "y").lower()
                changed = True
            self._env_overrides = {}
            for env, key in ENV_MAP.items():
                val = os.environ.get(env)
                if val:
                    self._env_overrides[key] = _coerce(_get(DEFAULTS, key), val)
            if changed or not self.path.exists():
                self.save()

    def save(self) -> None:
        with self._lock:
            data = copy.deepcopy(self._data)
            for key in SECRET_KEYS:
                try:
                    _set(data, key, secretstore.protect(_get(data, key)))
                except KeyError:
                    pass
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), "utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)

    # ----- access ------------------------------------------------------
    def get(self, dotted: str, default: Any = None) -> Any:
        with self._lock:
            if dotted in self._env_overrides:
                return self._env_overrides[dotted]
            try:
                return copy.deepcopy(_get(self._data, dotted))
            except KeyError:
                return default

    def set(self, dotted: str, value: Any, save: bool = True) -> None:
        self.update({dotted: value}, save=save, editable_only=False)

    def update(self, changes: dict[str, Any], save: bool = True, editable_only: bool = True) -> set[str]:
        applied: set[str] = set()
        with self._lock:
            for key, value in changes.items():
                if editable_only and not any(key == p or (p.endswith(".") and key.startswith(p)) for p in EDITABLE_PREFIXES):
                    raise PermissionError(f"setting '{key}' is not editable")
                try:
                    default = _get(DEFAULTS, key)
                except KeyError:
                    default = None
                    if editable_only:
                        raise KeyError(f"unknown setting '{key}'") from None
                _set(self._data, key, _coerce(default, value))
                applied.add(key)
            if save:
                self.save()
        for cb in list(self._listeners):
            try:
                cb(applied)
            except Exception:  # noqa: BLE001 - listeners must not break config writes
                pass
        return applied

    def on_change(self, cb: Callable[[set[str]], None]) -> None:
        self._listeners.append(cb)

    def public_view(self) -> dict[str, Any]:
        """Config for the HUD with secrets masked."""
        with self._lock:
            data = copy.deepcopy(self._data)
            for k, v in self._env_overrides.items():
                _set(data, k, v)
        key = data.get("anthropic_api_key", "")
        data["anthropic_api_key"] = ("•••• " + key[-4:]) if key else ""
        data["calls"]["ntfy_token"] = "••••" if data["calls"].get("ntfy_token") else ""
        data["telephony"]["sip"]["password"] = "••••" if data["telephony"]["sip"].get("password") else ""
        data["telephony"]["pin"] = "••••" if data["telephony"].get("pin") else ""
        data.pop("devices", None)
        return data
