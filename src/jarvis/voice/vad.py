"""Lightweight energy VAD with an adaptive noise floor — pure Python, no numpy.

Runs in the daemon on 20 ms frames of 16 kHz int16 audio (~50 tiny ops/sec).
Browser-side echo cancellation removes Jarvis's own voice, so this also
detects barge-in while Jarvis is speaking.
"""

from __future__ import annotations

import math
from array import array
from collections import deque

RATE = 16000
FRAME = 320  # 20 ms
FRAME_BYTES = FRAME * 2

try:
    _sumprod = math.sumprod  # Python 3.12+
except AttributeError:  # pragma: no cover
    def _sumprod(a, b):
        return sum(x * y for x, y in zip(a, b, strict=False))


def rms(frame: array) -> float:
    if not frame:
        return 0.0
    return math.sqrt(_sumprod(frame, frame) / len(frame))


class EnergyVAD:
    def __init__(self, silence_ms: int = 700, min_speech_ms: int = 220, max_utterance_s: float = 20.0,
                 start_ratio: float = 3.0, min_rms: float = 300.0, preroll_ms: int = 300):
        self.silence_frames = max(5, silence_ms // 20)
        self.min_speech_frames = max(3, min_speech_ms // 20)
        self.max_frames = int(max_utterance_s * 50)
        self.start_ratio = start_ratio
        self.min_rms = min_rms
        self.noise = 120.0
        self._buf = bytearray()
        self._pre: deque[bytes] = deque(maxlen=max(1, preroll_ms // 20))
        self._utt: list[bytes] = []
        self._loud_run = 0
        self._quiet_run = 0
        self._voiced = 0
        self.in_speech = False
        self.level = 0.0  # 0..1 for the reactor visualiser
        self.boost = 1.0  # >1 while Jarvis speaks on a phone line: line echo must not count as barge-in

    def reset(self) -> None:
        self._buf.clear()
        self._pre.clear()
        self._utt = []
        self._loud_run = self._quiet_run = self._voiced = 0
        self.in_speech = False

    def threshold(self) -> float:
        return max(self.min_rms, self.noise * self.start_ratio) * (self.boost if not self.in_speech else 1.0)

    def feed(self, pcm: bytes) -> list[tuple]:
        """Returns events: ("start",) and ("end", utterance_bytes)."""
        events: list[tuple] = []
        self._buf.extend(pcm)
        while len(self._buf) >= FRAME_BYTES:
            raw = bytes(self._buf[:FRAME_BYTES])
            del self._buf[:FRAME_BYTES]
            frame = array("h")
            frame.frombytes(raw)
            e = rms(frame)
            self.level = min(1.0, e / 6000.0)
            loud = e > self.threshold()
            if not self.in_speech:
                self._pre.append(raw)
                if loud:
                    self._loud_run += 1
                    if self._loud_run >= 3:
                        self.in_speech = True
                        self._utt = list(self._pre)
                        self._voiced = self._loud_run
                        self._quiet_run = 0
                        events.append(("start",))
                else:
                    self._loud_run = 0
                    self.noise = 0.95 * self.noise + 0.05 * max(40.0, e)
            else:
                self._utt.append(raw)
                if loud:
                    self._voiced += 1
                    self._quiet_run = 0
                else:
                    self._quiet_run += 1
                if self._quiet_run >= self.silence_frames or len(self._utt) >= self.max_frames:
                    audio = b"".join(self._utt)
                    voiced = self._voiced
                    self.reset()
                    if voiced >= self.min_speech_frames:
                        events.append(("end", audio))
                    else:
                        events.append(("cancel",))
        return events
