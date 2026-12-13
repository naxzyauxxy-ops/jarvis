"""Framing for the daemon <-> voice-worker channel (multiprocessing.connection, authkey-protected)."""

from __future__ import annotations

import json
import struct


def pack(header: dict, payload: bytes = b"") -> bytes:
    h = json.dumps(header, separators=(",", ":")).encode("utf-8")
    return struct.pack("<I", len(h)) + h + payload


def unpack(buf: bytes) -> tuple[dict, bytes]:
    (n,) = struct.unpack_from("<I", buf, 0)
    header = json.loads(buf[4:4 + n].decode("utf-8"))
    return header, bytes(buf[4 + n:])
