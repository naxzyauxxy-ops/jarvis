from datetime import datetime

from jarvis.comms.calls import CallManager, in_quiet_hours
from jarvis.events import EventBus


class FakeRinger:
    name = "fake"

    def __init__(self):
        self.rung = []

    async def ring(self, call, url, details):
        self.rung.append((call.id, url, details))
        return True, "ok"


def mk(config, killed=False):
    config.update({"calls.quiet_hours_enabled": False})
    r = FakeRinger()
    return CallManager(config, EventBus(), [r], is_killed=lambda: killed), r


def test_quiet_hours_crossing_midnight():
    assert in_quiet_hours("23:00", "07:00", datetime(2026, 1, 1, 23, 30))
    assert in_quiet_hours("23:00", "07:00", datetime(2026, 1, 1, 3, 0))
    assert not in_quiet_hours("23:00", "07:00", datetime(2026, 1, 1, 12, 0))
    assert in_quiet_hours("13:00", "14:00", datetime(2026, 1, 1, 13, 30))
    assert not in_quiet_hours("10:00", "10:00", datetime(2026, 1, 1, 10, 0))


async def test_call_and_cooldown_rollup(config):
    cm, r = mk(config)
    config.set("remote.public_url", "https://pc.tail.ts.net")
    res = await cm.place_call("Build done", reason_key="task")
    assert res["ok"] and len(r.rung) == 1
    assert r.rung[0][1].startswith("https://pc.tail.ts.net/comms/?call=")
    assert r.rung[0][2] == "Incoming call — tap Answer."  # details withheld by default
    call = cm.answer(res["call_id"], "device:phone")
    assert call and call.state == "active"
    cm.end(call)
    res2 = await cm.place_call("Build done again", reason_key="task")
    assert not res2["ok"] and "cooldown" in res2["message"]
    cm._last_by_key.clear()
    res3 = await cm.place_call("Third", reason_key="task")
    assert res3["ok"]
    briefing = [c for c in cm.calls if c.id == res3["call_id"]][0].briefing
    assert "Build done again" in briefing  # suppressed alert rolled into next call


async def test_dnd_hourly_cap_and_kill(config):
    cm, r = mk(config)
    config.set("calls.dnd", True)
    assert not (await cm.place_call("x"))["ok"]
    config.set("calls.dnd", False)
    config.set("calls.max_per_hour", 2)
    for i in range(2):
        res = await cm.place_call(f"c{i}", reason_key=f"k{i}")
        cm.decline(res["call_id"], "me")
    assert "limit" in (await cm.place_call("c3", reason_key="k3"))["message"]
    killed, _ = mk(config, killed=True)
    assert not (await killed.place_call("x", force=True))["ok"]


async def test_one_call_at_a_time_and_inbound(config):
    cm, _ = mk(config)
    a = await cm.place_call("a", reason_key="a")
    assert "already on a call" in (await cm.place_call("b", reason_key="b"))["message"]
    assert cm.decline(a["call_id"], "me")
    inbound = cm.start_inbound("local-hud")
    assert inbound.direction == "inbound" and inbound.state == "active"
