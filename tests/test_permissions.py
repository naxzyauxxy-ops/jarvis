import asyncio
from pathlib import Path

import pytest

from jarvis.events import EventBus
from jarvis.security.permissions import (
    ActionContext,
    ApprovalBroker,
    PermissionDenied,
    Tier,
    path_tier,
)


def test_tier_parse():
    assert Tier.parse("read-only") == Tier.READ_ONLY
    assert Tier.parse("ELEVATED") == Tier.ELEVATED
    assert Tier.parse(None) == Tier.STANDARD


def test_path_tiers(tmp_path):
    root = tmp_path / "Documents"
    root.mkdir()
    roots = [root.resolve()]
    assert path_tier((root / "a.txt").resolve(), roots, write=False) == Tier.READ_ONLY
    assert path_tier((root / "a.txt").resolve(), roots, write=True) == Tier.STANDARD
    assert path_tier((tmp_path / "other.txt").resolve(), roots, write=False) == Tier.ELEVATED
    assert path_tier((root / ".ssh" / "id_rsa").resolve(), roots, write=False) == Tier.ELEVATED
    assert path_tier(Path("/etc/passwd"), roots, write=False) == Tier.ELEVATED


async def test_broker_tier_ceiling(config):
    b = ApprovalBroker(config, EventBus())
    ctx = ActionContext("t", Tier.READ_ONLY)
    await b.check(ctx, Tier.READ_ONLY, "ok")
    with pytest.raises(PermissionDenied):
        await b.check(ctx, Tier.STANDARD, "too high")


async def test_elevated_needs_approval(config):
    bus = EventBus()
    b = ApprovalBroker(config, bus)
    q = bus.subscribe()
    ctx = ActionContext("t", Tier.ELEVATED)
    task = asyncio.create_task(b.check(ctx, Tier.ELEVATED, "delete stuff"))
    ev = await asyncio.wait_for(q.get(), 1)
    assert ev["type"] == "approval_request" and ev["summary"] == "delete stuff"
    assert b.resolve(ev["id"], True)
    await asyncio.wait_for(task, 1)

    task = asyncio.create_task(b.check(ctx, Tier.ELEVATED, "again"))
    await asyncio.sleep(0.01)
    appr = next(iter(b.pending.values()))
    with pytest.raises(PermissionDenied):
        b.resolve(appr.id, True, can_approve_elevated=False)
    b.resolve(appr.id, False)
    with pytest.raises(PermissionDenied):
        await asyncio.wait_for(task, 1)


async def test_approval_timeout_denies(config):
    config.set("permissions.approval_timeout_s", 0)
    b = ApprovalBroker(config, EventBus())
    with pytest.raises(PermissionDenied):
        await b.check(ActionContext("t", Tier.ELEVATED), Tier.ELEVATED, "x")


async def test_kill_switch_blocks_everything(config):
    b = ApprovalBroker(config, EventBus())
    b.kill_switch = True
    with pytest.raises(PermissionDenied):
        await b.check(ActionContext("t", Tier.ELEVATED), Tier.READ_ONLY, "read")
