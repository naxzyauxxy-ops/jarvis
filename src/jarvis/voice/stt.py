"""Speech-to-text with faster-whisper (CTranslate2, INT8, capped threads). Worker process only."""

from __future__ import annotations

import sys
import types

import numpy as np

from .. import paths

try:  # faster-whisper imports PyAV only to decode audio *files*; we pass raw PCM, so the
    import av  # noqa: F401  # ~100 MB FFmpeg build is left out of the .exe and replaced by a stub.
except ImportError:
    sys.modules["av"] = types.ModuleType("av")

HALLUCINATIONS = {"thank you.", "thanks for watching!", "thank you for watching.", "you", ".", "bye.", "thanks."}


class WhisperSTT:
    def __init__(self, model: str, threads: int):
        from faster_whisper import WhisperModel

        self.model = WhisperModel(
            model, device="cpu", compute_type="int8", cpu_threads=threads, num_workers=1,
            download_root=str(paths.models_dir() / "whisper"),
        )
        self.english_only = model.endswith(".en")

    def transcribe(self, pcm16: bytes) -> str:
        audio = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
        if audio.size < 16000 * 0.25:
            return ""
        segments, _info = self.model.transcribe(
            audio, language="en" if self.english_only else None, beam_size=1, best_of=1,
            temperature=0.0, condition_on_previous_text=False, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 300}, without_timestamps=True,
        )
        parts = []
        for s in segments:
            if s.no_speech_prob > 0.6 and s.avg_logprob < -1.0:
                continue
            parts.append(s.text.strip())
        text = " ".join(p for p in parts if p).strip()
        if text.lower() in HALLUCINATIONS and audio.size < 16000 * 1.5:
            return ""
        return text
