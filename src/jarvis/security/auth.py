"""Authentication.

* The desktop HUD gets an in-memory *local session token* minted each time the
  daemon starts — it is never written to disk.
* Remote devices (your phone over Tailscale) pair once with a 6-digit code that
  is shown only in the local HUD, is single-use and expires after 5 minutes.
  The resulting device token is stored only as a SHA-256 hash and can be revoked.
* Failed pairing attempts are rate limited, and pausing remote access instantly
  rejects every device token.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field

from ..config import Config
from .permissions import Tier

PAIR_TTL_S = 300
MAX_PAIR_FAILURES = 5
PAIR_LOCKOUT_S = 300


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Session:
    kind: str                 # "local" | "device"
    name: str
    max_tier: Tier
    device_id: str | None = None
    meta: dict = field(default_factory=dict)

    @property
    def is_local(self) -> bool:
        return self.kind == "local"

    @property
    def actor(self) -> str:
        return "local-hud" if self.is_local else f"device:{self.name}"


class AuthError(Exception):
    def __init__(self, message: str, status: int = 401):
        super().__init__(message)
        self.status = status


class AuthManager:
    def __init__(self, config: Config):
        self.config = config
        self._local_tokens: set[str] = set()
        self._pair_code: tuple[str, float] | None = None
        self._pair_failures: list[float] = []
        self.local_token = self.mint_local_token()

    # ----- local ---------------------------------------------------------
    def mint_local_token(self) -> str:
        tok = secrets.token_urlsafe(32)
        self._local_tokens.add(tok)
        return tok

    # ----- pairing -------------------------------------------------------
    def start_pairing(self) -> dict:
        code = f"{secrets.randbelow(1_000_000):06d}"
        self._pair_code = (code, time.time() + PAIR_TTL_S)
        return {"code": code, "expires_in": PAIR_TTL_S}

    def complete_pairing(self, code: str, device_name: str) -> dict:
        now = time.time()
        self._pair_failures = [t for t in self._pair_failures if now - t < PAIR_LOCKOUT_S]
        if len(self._pair_failures) >= MAX_PAIR_FAILURES:
            raise AuthError("too many attempts — try again in a few minutes", 429)
        if self.config.get("remote.paused"):
            raise AuthError("remote access is paused", 403)
        pending = self._pair_code
        if not pending or now > pending[1] or not hmac.compare_digest(pending[0], str(code).strip()):
            self._pair_failures.append(now)
            raise AuthError("invalid or expired pairing code", 401)
        self._pair_code = None
        token = secrets.token_urlsafe(32)
        device = {
            "id": secrets.token_hex(6),
            "name": (device_name or "Phone").strip()[:40],
            "token_hash": _hash(token),
            "created": now,
            "last_seen": now,
            "max_tier": self.config.get("remote.max_tier", "standard"),
        }
        devices = self.config.get("devices", [])
        devices.append(device)
        self.config.set("devices", devices)
        return {"token": token, "device_id": device["id"], "name": device["name"]}

    def list_devices(self) -> list[dict]:
        return [{k: v for k, v in d.items() if k != "token_hash"} for d in self.config.get("devices", [])]

    def revoke_device(self, device_id: str) -> bool:
        devices = self.config.get("devices", [])
        kept = [d for d in devices if d["id"] != device_id]
        if len(kept) == len(devices):
            return False
        self.config.set("devices", kept)
        return True

    # ----- verification --------------------------------------------------
    def authenticate(self, token: str | None) -> Session:
        if not token:
            raise AuthError("missing token")
        for t in self._local_tokens:
            if hmac.compare_digest(t, token):
                return Session("local", "Desktop", Tier.parse(self.config.get("permissions.max_tier")))
        h = _hash(token)
        for d in self.config.get("devices", []):
            if hmac.compare_digest(d["token_hash"], h):
                if self.config.get("remote.paused"):
                    raise AuthError("remote access is paused", 403)
                d_tier = Tier.parse(d.get("max_tier", "standard"))
                ceiling = Tier.parse(self.config.get("remote.max_tier", "standard"))
                local_ceiling = Tier.parse(self.config.get("permissions.max_tier"))
                tier = min(d_tier, ceiling, local_ceiling)
                self._touch(d["id"])
                return Session("device", d["name"], tier, device_id=d["id"])
        raise AuthError("invalid token")

    def _touch(self, device_id: str) -> None:
        devices = self.config.get("devices", [])
        now = time.time()
        for d in devices:
            if d["id"] == device_id and now - d.get("last_seen", 0) > 300:
                d["last_seen"] = now
                self.config.set("devices", devices)
                break
