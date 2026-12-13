"""On-disk cache of synthesized Jarvis phrases (24 kHz mono int16 WAV).

Reading a cached phrase needs no model at all, so recurring alerts play
instantly with no CPU spike — even when the voice worker is not running.
"""

from __future__ import annotations

import hashlib
import sys
import wave
from pathlib import Path

from .. import paths

RATE = 24000

COMMON_PHRASES = [
    "Establishing uplink, {title}.",
    "At your service, {title}.",
    "Task complete, {title}.",
    "Claude Code build finished, {title}.",
    "I'm afraid the task failed, {title}.",
    "Incoming call, {title}.",
    "One moment, {title}.",
    "Very good, {title}.",
    "Understood. Cancelled.",
    "Shall I proceed, {title}?",
    "Ending the call. Goodbye, {title}.",
    "Remote access paused.",
    "Kill switch engaged. All operations halted.",
    "I didn't quite catch that, {title}.",
    "Downloading my voice matrix. This only happens once.",
    "Please enter your access code, followed by the hash key.",
    "Access granted.",
    "That code is incorrect.",
    "Access denied. Goodbye.",
]


def voice_signature(config) -> str:
    v = config.get("voice", {})
    engine = v.get("tts_engine", "kokoro")
    voice = {"kokoro": v.get("kokoro_voice"), "piper": v.get("piper_voice")}.get(engine, "sapi")
    return f"{engine}:{voice}:{v.get('speed', 1.0)}"


def render(phrase: str, config) -> str:
    return phrase.format(title=config.get("user_title", "sir"))


def path_for(text: str, signature: str) -> Path:
    digest = hashlib.sha1(f"{signature}|{text.strip()}".encode()).hexdigest()[:20]
    return paths.phrase_cache_dir() / f"{digest}.wav"


def lookup(text: str, signature: str) -> Path | None:
    p = path_for(text, signature)
    return p if p.exists() and p.stat().st_size > 44 else None


def read_pcm(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        if w.getframerate() != RATE or w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise ValueError("unexpected cached audio format")
        return w.readframes(w.getnframes())


def write_wav(path: Path, pcm: bytes, rate: int = RATE) -> None:
    tmp = path.with_suffix(".tmp")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    tmp.replace(path)


def missing_phrases(config) -> list[tuple[str, str]]:
    sig = voice_signature(config)
    out = []
    for p in COMMON_PHRASES:
        text = render(p, config)
        if not lookup(text, sig):
            out.append((text, str(path_for(text, sig))))
    return out


def play_local(path: Path) -> bool:
    """Play a cached WAV on the PC speakers without loading anything heavy."""
    if sys.platform == "win32":
        import winsound

        winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        return True
    return False
