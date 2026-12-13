"""Protect secrets at rest. On Windows uses DPAPI (bound to the current user account)."""

from __future__ import annotations

import base64
import sys


def protect(secret: str) -> str:
    if not secret:
        return ""
    if sys.platform == "win32":
        try:
            return "dpapi:" + base64.b64encode(_dpapi(secret.encode("utf-8"), encrypt=True)).decode()
        except OSError:
            pass
    return "plain:" + secret


def unprotect(stored: str) -> str:
    if not stored:
        return ""
    if stored.startswith("dpapi:"):
        if sys.platform != "win32":
            return ""
        try:
            return _dpapi(base64.b64decode(stored[6:]), encrypt=False).decode("utf-8")
        except (OSError, ValueError):
            return ""
    if stored.startswith("plain:"):
        return stored[6:]
    return stored


def _dpapi(data: bytes, encrypt: bool) -> bytes:  # pragma: no cover - Windows only
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = BLOB()
    entropy_raw = b"JARVIS-local-secret"
    ent_buf = ctypes.create_string_buffer(entropy_raw, len(entropy_raw))
    entropy = BLOB(len(entropy_raw), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_char)))
    fn = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
    if encrypt:
        ok = fn(ctypes.byref(blob_in), "JARVIS", ctypes.byref(entropy), None, None, flags, ctypes.byref(blob_out))
    else:
        ok = fn(ctypes.byref(blob_in), None, ctypes.byref(entropy), None, None, flags, ctypes.byref(blob_out))
    if not ok:
        raise OSError("DPAPI operation failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)
