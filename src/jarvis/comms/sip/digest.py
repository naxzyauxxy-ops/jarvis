"""HTTP Digest authentication for SIP (RFC 3261 §22, RFC 2617, RFC 8760 SHA-256)."""

from __future__ import annotations

import hashlib
import re
import secrets

_PARAM = re.compile(r'(\w+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]+))')


def parse_challenge(header: str) -> dict[str, str]:
    scheme, _, rest = header.strip().partition(" ")
    if scheme.lower() != "digest":
        return {}
    return {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3)) for m in _PARAM.finditer(rest)}


def _h(algorithm: str, data: str) -> str:
    fn = hashlib.sha256 if algorithm.upper().startswith("SHA-256") else hashlib.md5
    return fn(data.encode()).hexdigest()


class DigestState:
    """Remembers the last challenge so nonce counts increase correctly on re-use."""

    def __init__(self):
        self.challenge: dict[str, str] = {}
        self.nc = 0

    def update(self, header: str) -> bool:
        ch = parse_challenge(header)
        if not ch or "nonce" not in ch:
            return False
        algo = ch.get("algorithm", "MD5").upper()
        if algo not in ("MD5", "SHA-256"):  # *-sess variants not used by mainstream trunks
            return False
        if ch.get("nonce") != self.challenge.get("nonce"):
            self.nc = 0
        self.challenge = ch
        return True

    def authorization(self, method: str, uri: str, username: str, password: str) -> str:
        ch = self.challenge
        realm, nonce = ch.get("realm", ""), ch["nonce"]
        algo = ch.get("algorithm", "MD5")
        ha1 = _h(algo, f"{username}:{realm}:{password}")
        ha2 = _h(algo, f"{method}:{uri}")
        parts = [f'username="{username}"', f'realm="{realm}"', f'nonce="{nonce}"', f'uri="{uri}"']
        qops = [q.strip() for q in ch.get("qop", "").split(",") if q.strip()]
        if "auth" in qops:
            self.nc += 1
            nc = f"{self.nc:08x}"
            cnonce = secrets.token_hex(8)
            resp = _h(algo, f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")
            parts += [f'response="{resp}"', "qop=auth", f"nc={nc}", f'cnonce="{cnonce}"']
        else:
            parts.append(f'response="{_h(algo, f"{ha1}:{nonce}:{ha2}")}"')
        parts.append(f"algorithm={algo}")
        if "opaque" in ch:
            parts.append(f'opaque="{ch["opaque"]}"')
        return "Digest " + ", ".join(parts)
