"""Text-to-speech backends. Worker process only. All output: mono int16 @ 24 kHz.

Kokoro (default, British 'bm_george' voice) and Piper run on ONNX Runtime with
the CPU memory arena and memory-pattern planning disabled so RAM stays flat,
and with intra-op threads capped.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import wave

import numpy as np

from . import models

RATE = 24000


def _session_options(threads: int):
    import onnxruntime as ort

    so = ort.SessionOptions()
    so.intra_op_num_threads = threads
    so.inter_op_num_threads = 1
    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    so.enable_cpu_mem_arena = False
    so.enable_mem_pattern = False
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    so.log_severity_level = 3
    return so


def to_int16(samples: np.ndarray, rate: int) -> bytes:
    samples = np.asarray(samples, dtype=np.float32).reshape(-1)
    if rate != RATE and samples.size:
        n = int(round(samples.size * RATE / rate))
        samples = np.interp(np.linspace(0, samples.size - 1, n), np.arange(samples.size), samples).astype(np.float32)
    return (np.clip(samples, -1.0, 1.0) * 32767).astype(np.int16).tobytes()


class KokoroTTS:
    name = "kokoro"

    def __init__(self, voice: str, lang: str, speed: float, threads: int, progress=None):
        import onnxruntime as ort
        from kokoro_onnx import Kokoro

        model_path, voices_path = models.kokoro_paths(progress)
        session = ort.InferenceSession(str(model_path), sess_options=_session_options(threads),
                                       providers=["CPUExecutionProvider"])
        self.kokoro = Kokoro.from_session(session, str(voices_path))
        self.voice, self.lang, self.speed = voice, lang, speed

    def synth(self, text: str) -> bytes:
        samples, rate = self.kokoro.create(text, voice=self.voice, speed=self.speed, lang=self.lang)
        return to_int16(samples, rate)


class PiperTTS:
    name = "piper"

    def __init__(self, voice: str, speed: float, threads: int, progress=None):
        import json

        import onnxruntime as ort
        from piper import PiperVoice  # piper-tts >= 1.3
        from piper.config import PiperConfig

        model_path, cfg_path = models.piper_paths(voice, progress)
        session = ort.InferenceSession(str(model_path), sess_options=_session_options(threads),
                                       providers=["CPUExecutionProvider"])
        config = PiperConfig.from_dict(json.loads(cfg_path.read_text("utf-8")))
        try:
            self.voice = PiperVoice(session=session, config=config)
        except TypeError:  # API drift: fall back to the library loader
            self.voice = PiperVoice.load(str(model_path), config_path=str(cfg_path))
        self.rate = config.sample_rate
        self.length_scale = 1.0 / max(0.5, speed)

    def synth(self, text: str) -> bytes:
        from piper.config import SynthesisConfig

        syn = SynthesisConfig(length_scale=self.length_scale)
        chunks = [c.audio_int16_bytes for c in self.voice.synthesize(text, syn_config=syn)]
        pcm = np.frombuffer(b"".join(chunks), dtype=np.int16).astype(np.float32) / 32768.0
        return to_int16(pcm, self.rate)


class SapiTTS:
    """Zero-download fallback using Windows' built-in speech (prefers an en-GB male voice)."""

    name = "sapi"

    def __init__(self, speed: float = 1.0):
        if sys.platform != "win32":
            raise RuntimeError("SAPI is only available on Windows")
        self.rate_adj = int(max(-10, min(10, (speed - 1.0) * 10)))

    def synth(self, text: str) -> bytes:
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        script = (
            "Add-Type -AssemblyName System.Speech;"
            "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
            "$v=$s.GetInstalledVoices()|%{$_.VoiceInfo}|?{$_.Culture.Name -eq 'en-GB'}|Select -First 1;"
            "if($v){$s.SelectVoice($v.Name)};"
            f"$s.Rate={self.rate_adj};"
            "$s.SetOutputToWaveFile($env:JARVIS_WAV);"
            "$s.Speak([Console]::In.ReadToEnd());$s.Dispose()"
        )
        try:
            subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                           input=text.encode("utf-8"), env={**os.environ, "JARVIS_WAV": path},
                           capture_output=True, timeout=60, creationflags=0x08000000, check=True)
            with wave.open(path, "rb") as w:
                rate, width, ch = w.getframerate(), w.getsampwidth(), w.getnchannels()
                raw = w.readframes(w.getnframes())
            pcm = np.frombuffer(raw, dtype=np.int16 if width == 2 else np.uint8).astype(np.float32)
            pcm = pcm / 32768.0 if width == 2 else (pcm - 128) / 128.0
            if ch > 1:
                pcm = pcm.reshape(-1, ch).mean(axis=1)
            return to_int16(pcm, rate)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass


def create(voice_cfg: dict, threads: int, progress=None):
    engine = voice_cfg.get("tts_engine", "kokoro")
    speed = float(voice_cfg.get("speed", 1.0))
    errors = []
    order = [engine] + [e for e in ("kokoro", "piper", "sapi") if e != engine]
    for name in order:
        try:
            if name == "kokoro":
                return KokoroTTS(voice_cfg.get("kokoro_voice", "bm_george"), voice_cfg.get("kokoro_lang", "en-gb"),
                                 speed, threads, progress)
            if name == "piper":
                return PiperTTS(voice_cfg.get("piper_voice", "en_GB-alan-medium"), speed, threads, progress)
            if name == "sapi":
                return SapiTTS(speed)
        except Exception as e:  # noqa: BLE001 - try the next engine
            errors.append(f"{name}: {e}")
    raise RuntimeError("No TTS engine available — " + "; ".join(errors))
