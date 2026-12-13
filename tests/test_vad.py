import math
from array import array

from jarvis.voice.vad import EnergyVAD


def tone(seconds, amp=8000, freq=220):
    n = int(16000 * seconds)
    return array("h", (int(amp * math.sin(2 * math.pi * freq * i / 16000)) for i in range(n))).tobytes()


def silence(seconds):
    return bytes(int(16000 * seconds) * 2)


def test_silence_produces_nothing():
    v = EnergyVAD()
    assert v.feed(silence(2)) == []


def test_utterance_detected():
    v = EnergyVAD(silence_ms=500)
    events = v.feed(silence(0.5) + tone(1.0) + silence(1.0))
    kinds = [e[0] for e in events]
    assert kinds == ["start", "end"]
    audio = events[1][1]
    assert 1.0 <= len(audio) / 32000 <= 2.0  # utterance + preroll + trailing silence


def test_click_is_cancelled():
    v = EnergyVAD(silence_ms=300, min_speech_ms=300)
    kinds = [e[0] for e in v.feed(silence(0.3) + tone(0.08) + silence(1.0))]
    assert "end" not in kinds


def test_streaming_in_small_chunks():
    v = EnergyVAD(silence_ms=400)
    data = silence(0.3) + tone(0.8) + silence(0.8)
    events = []
    for i in range(0, len(data), 333):
        events += v.feed(data[i:i + 333])
    assert [e[0] for e in events] == ["start", "end"]
