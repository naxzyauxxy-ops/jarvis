"""Permission tiers, path containment and the human-approval broker."""

from __future__ import annotations

import asyncio
import enum
import os
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..config import Config
    from ..events import EventBus


class Tier(enum.IntEnum):
    READ_ONLY = 0
    STANDARD = 1
    ELEVATED = 2

    @classmethod
    def parse(cls, value: str | int | Tier | None) -> Tier:
        if isinstance(value, Tier):
            return value
        if isinstance(value, int):
            return Tier(max(0, min(2, value)))
        v = (value or "standard").strip().lower().replace("-", "_")
        return {"read_only": cls.READ_ONLY, "readonly": cls.READ_ONLY, "read": cls.READ_ONLY,
                "standard": cls.STANDARD, "elevated": cls.ELEVATED}.get(v, cls.STANDARD)

    @property
    def label(self) -> str:
        return self.name.lower()


def default_roots(config: Config) -> list[Path]:
    home = Path.home()
    roots = [home / n for n in ("Documents", "Desktop", "Downloads", "Pictures", "Music", "Videos")]
    ws = config.get("claude_code.workspace")
    if ws:
        roots.append(Path(ws))
    roots += [Path(p) for p in config.get("permissions.allowed_roots", []) if p]
    out = []
    for r in roots:
        try:
            out.append(r.expanduser().resolve())
        except OSError:
            continue
    return out


def resolve_path(raw: str) -> Path:
    p = Path(os.path.expandvars(os.path.expanduser(raw.strip().strip('"'))))
    if not p.is_absolute():
        p = Path.home() / p
    return p.resolve()


def is_within(path: Path, roots: list[Path]) -> bool:
    for root in roots:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            continue
    return False


SENSITIVE_PARTS = {".ssh", ".gnupg", ".aws", ".azure", ".kube", "credentials", "AppData"}


def path_tier(path: Path, roots: list[Path], write: bool) -> Tier:
    """Tier needed to touch a path: inside allowed roots is cheap, anywhere else is elevated."""
    if any(part in SENSITIVE_PARTS for part in path.parts):
        return Tier.ELEVATED
    if sys.platform == "win32" and str(path).lower().startswith(("c:\\windows", "c:\\program files")):
        return Tier.ELEVATED
    if is_within(path, roots):
        return Tier.STANDARD if write else Tier.READ_ONLY
    return Tier.ELEVATED


@dataclass
class ActionContext:
    actor: str
    max_tier: Tier
    channel: str = "hud"                 # hud | voice | schedule | system
    can_approve_elevated: bool = True    # may this origin approve elevated actions?
    meta: dict = field(default_factory=dict)


@dataclass
class Approval:
    id: str
    summary: str
    actor: str
    channel: str
    created: float
    future: asyncio.Future
    key: str = ""
    can_approve_here: bool = True


class PermissionDenied(Exception):
    pass


class ApprovalBroker:
    """Holds elevated actions until a human approves them in the HUD or by voice."""

    def __init__(self, config: Config, bus: EventBus):
        self.config = config
        self.bus = bus
        self.pending: dict[str, Approval] = {}
        self.kill_switch = False

    async def check(self, ctx: ActionContext, needed: Tier, summary: str) -> None:
        if self.kill_switch:
            raise PermissionDenied("Kill switch engaged — all actions are frozen.")
        if needed > ctx.max_tier:
            raise PermissionDenied(
                f"This needs '{needed.label}' permission but this session is limited to '{ctx.max_tier.label}'."
            )
        if needed == Tier.ELEVATED and self.config.get("permissions.approve_elevated", True):
            approved = await self.request(ctx, summary)
            if not approved:
                raise PermissionDenied("Not authorised by the user.")

    async def request(self, ctx: ActionContext, summary: str) -> bool:
        loop = asyncio.get_running_loop()
        key = ctx.meta.get("key", ctx.channel)
        appr = Approval(secrets.token_hex(4), summary, ctx.actor, ctx.channel, time.time(), loop.create_future(),
                        key=key, can_approve_here=ctx.can_approve_elevated)
        self.pending[appr.id] = appr
        self.bus.publish("approval_request", id=appr.id, summary=summary, actor=ctx.actor, channel=ctx.channel,
                         key=key, can_approve_here=ctx.can_approve_elevated)
        timeout = float(self.config.get("permissions.approval_timeout_s", 120))
        try:
            return await asyncio.wait_for(asyncio.shield(appr.future), timeout)
        except TimeoutError:
            return False
        finally:
            self.pending.pop(appr.id, None)
            self.bus.publish("approval_resolved", id=appr.id)

    def resolve(self, approval_id: str, approved: bool, can_approve_elevated: bool = True) -> bool:
        appr = self.pending.get(approval_id)
        if not appr or appr.future.done():
            return False
        if approved and not can_approve_elevated:
            raise PermissionDenied("This device may not approve elevated actions.")
        appr.future.set_result(bool(approved))
        return True

    def latest_for_key(self, key: str) -> Approval | None:
        items = [a for a in self.pending.values() if a.key == key]
        return max(items, key=lambda a: a.created) if items else None

    def deny_all(self) -> None:
        for appr in list(self.pending.values()):
            if not appr.future.done():
                appr.future.set_result(False)

    def snapshot(self) -> list[dict]:
        return [{"id": a.id, "summary": a.summary, "actor": a.actor, "channel": a.channel, "created": a.created}
                for a in self.pending.values()]
