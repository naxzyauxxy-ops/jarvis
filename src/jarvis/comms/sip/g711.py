"""G.711 μ-law / A-law codecs and telephone-band resampling, pure Python (no audioop, no numpy).

Decoding uses a 256-entry table; encoding a 65536-entry table built once on first
use (~64 KB per law, only while a phone call is active).
"""

from __future__ import annotations

import sys
from array import array

_BIG = sys.byteorder == "big"


def _ulaw_decode_byte(u: int) -> int:
    u = ~u & 0xFF
    sign, exponent, mantissa = u & 0x80, (u >> 4) & 0x07, u & 0x0F
    sample = ((mantissa << 3) + 0x84) << exponent
    sample -= 0x84
    return -sample if sign else sample


def _alaw_decode_byte(a: int) -> int:
    a ^= 0x55
    sign, exponent, mantissa = a & 0x80, (a >> 4) & 0x07, a & 0x0F
    if exponent == 0:
        sample = (mantissa << 4) + 8
    else:
        sample = ((mantissa << 4) + 0x108) << (exponent - 1)
    return sample if sign else -sample


def _ulaw_encode_sample(s: int) -> int:
    BIAS, CLIP = 0x84, 32635
    sign = 0x80 if s < 0 else 0
    if s < 0:
        s = -s
    s = min(s, CLIP) + BIAS
    exponent = 7
    mask = 0x4000
    while exponent > 0 and not (s & mask):
        exponent -= 1
        mask >>= 1
    mantissa = (s >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


def _alaw_encode_sample(s: int) -> int:
    sign = 0x80 if s >= 0 else 0
    if s < 0:
        s = -s - 1 if s > -32768 else 32767
    s = min(s, 32767) >> 3  # 13-bit magnitude
    if s < 32:
        exponent, mantissa = 0, s >> 1
    else:
        exponent = s.bit_length() - 5
        mantissa = (s >> exponent) & 0x0F
    return (sign | (exponent << 4) | mantissa) ^ 0x55


_DEC: dict[str, list[int]] = {}
_ENC: dict[str, bytes] = {}


def _dec_table(law: str) -> list[int]:
    t = _DEC.get(law)
    if t is None:
        f = _ulaw_decode_byte if law == "pcmu" else _alaw_decode_byte
        t = _DEC[law] = [f(i) for i in range(256)]
    return t


def _enc_table(law: str) -> bytes:
    t = _ENC.get(law)
    if t is None:
        f = _ulaw_encode_sample if law == "pcmu" else _alaw_encode_sample
        # index = sample & 0xFFFF (two's complement)
        t = _ENC[law] = bytes(f(i - 65536 if i >= 32768 else i) for i in range(65536))
    return t


def decode(payload: bytes, law: str = "pcmu") -> bytes:
    """G.711 bytes -> int16 little-endian PCM bytes."""
    t = _dec_table(law)
    out = array("h", [t[b] for b in payload])
    if _BIG:
        out.byteswap()
    return out.tobytes()


def encode(pcm: bytes, law: str = "pcmu") -> bytes:
    """int16 little-endian PCM bytes -> G.711 bytes."""
    t = _enc_table(law)
    a = array("H")
    a.frombytes(pcm[: len(pcm) & ~1])
    if _BIG:
        a.byteswap()
    return bytes(t[s] for s in a)


def silence(law: str, n: int = 160) -> bytes:
    return bytes([0xFF if law == "pcmu" else 0xD5]) * n


# ----- resampling (telephone band) ---------------------------------------
# 9-tap low-pass (cut-off ~3.4 kHz at 24 kHz), integer weights summing to 64.
_H = (1, 3, 7, 11, 20, 11, 7, 3, 1)
_HSUM = sum(_H)


def _samples(pcm: bytes) -> array:
    a = array("h")
    a.frombytes(pcm[: len(pcm) & ~1])
    if _BIG:
        a.byteswap()
    return a


def _bytes(a: array) -> bytes:
    if _BIG:
        a.byteswap()
    return a.tobytes()


def down_24k_to_8k(pcm24: bytes) -> bytes:
    """Low-pass + decimate by 3. Vectorised via strided slices (≈8 ms CPU per second of audio)."""
    x = _samples(pcm24)
    n = len(x) // 3
    if n == 0:
        return b""
    pad = array("h", [0, 0, 0, 0]) + x + array("h", [0] * 8)
    taps = [pad[k::3][:n] for k in range(9)]
    h0, h1, h2, h3, h4, h5, h6, h7, h8 = _H
    out = array("h", [
        max(-32768, min(32767, (h0 * a + h1 * b + h2 * c + h3 * d + h4 * e + h5 * f + h6 * g + h7 * hh + h8 * i) // _HSUM))
        for a, b, c, d, e, f, g, hh, i in zip(*taps, strict=False)
    ])
    return _bytes(out)


def up_8k_to_16k(pcm8: bytes) -> bytes:
    """Linear interpolation x2 for Whisper (which expects 16 kHz)."""
    x = _samples(pcm8)
    if not x:
        return b""
    nxt = x[1:] + array("h", [x[-1]])
    out = array("h", [0]) * (2 * len(x))
    out[0::2] = x
    out[1::2] = array("h", [(a + b) >> 1 for a, b in zip(x, nxt, strict=False)])
    return _bytes(out)


def down_16k_to_8k(pcm16: bytes) -> bytes:
    x = _samples(pcm16)
    n = len(x) // 2
    out = array("h", [(a + b) >> 1 for a, b in zip(x[0::2][:n], x[1::2][:n], strict=False)])
    return _bytes(out)


def up_8k_to_24k(pcm8: bytes) -> bytes:
    x = _samples(pcm8)
    if not x:
        return b""
    nxt = x[1:] + array("h", [x[-1]])
    out = array("h", [0]) * (3 * len(x))
    out[0::3] = x
    out[1::3] = array("h", [(2 * a + b) // 3 for a, b in zip(x, nxt, strict=False)])
    out[2::3] = array("h", [(a + 2 * b) // 3 for a, b in zip(x, nxt, strict=False)])
    return _bytes(out)
