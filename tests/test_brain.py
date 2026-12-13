"""Brain tool loop against a scripted fake Claude client (no network)."""

import asyncio
from types import SimpleNamespace as NS

from jarvis.app import Jarvis
from jarvis.security.permissions import ActionContext, Tier


class FakeStream:
    def __init__(self, msg):
        self.msg = msg

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        async def gen():
            for b in self.msg.content:
                if b.type == "text":
                    yield NS(type="text", text=b.text)
        return gen()

    async def get_final_message(self):
        return self.msg


class FakeClient:
    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        self.beta = NS(messages=NS(stream=self._stream))
        self.messages = NS(stream=self._stream)

    def _stream(self, **kw):
        self.requests.append({**kw, "messages": list(kw["messages"])})
        return FakeStream(self.script.pop(0))


def msg(*blocks, stop="end_turn"):
    return NS(content=list(blocks), stop_reason=stop, usage=NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=0))


async def test_tool_loop_with_approval(config, tmp_path):
    core = Jarvis(config)
    target = tmp_path / "victim.txt"
    target.write_text("x")
    fake = FakeClient([
        msg(NS(type="text", text="Deleting it now."),
            NS(type="tool_use", id="tu1", name="delete_path", input={"path": str(target)}), stop="tool_use"),
        msg(NS(type="text", text="Done, sir.")),
    ])
    core.brain._client = fake
    core.brain._client_key = None
    q = core.bus.subscribe()
    streamed = []
    ctx = ActionContext("local-hud", Tier.ELEVATED, channel="hud")
    task = asyncio.create_task(core.brain.ask("hud:test", "delete victim.txt", ctx, on_text=streamed.append))
    while True:
        ev = await asyncio.wait_for(q.get(), 20)
        if ev["type"] == "approval_request":
            break
    assert "DELETE" in ev["summary"]
    core.broker.resolve(ev["id"], True)
    reply = await asyncio.wait_for(task, 20)
    assert reply == "Deleting it now.\nDone, sir."
    assert not target.exists()
    req = fake.requests[0]
    assert req["model"] == "claude-opus-5-5" and req["thinking"] == {"type": "adaptive"}
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert all(t["eager_input_streaming"] for t in req["tools"])
    tool_result = fake.requests[1]["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result" and tool_result["tool_use_id"] == "tu1" and "is_error" not in tool_result


async def test_denied_tier_reports_error_to_model(config):
    core = Jarvis(config)
    fake = FakeClient([
        msg(NS(type="tool_use", id="tu1", name="run_shell", input={"command": "format c:"}), stop="tool_use"),
        msg(NS(type="text", text="I'm not permitted to do that.")),
    ])
    core.brain._client = fake
    ctx = ActionContext("device:phone", Tier.STANDARD, channel="voice")
    reply = await core.brain.ask("v", "wipe the disk", ctx)
    assert "not permitted" in reply
    res = fake.requests[1]["messages"][-1]["content"][0]
    assert res["is_error"] and "PERMISSION DENIED" in res["content"]


async def test_invalid_tool_input_is_rejected(config):
    core = Jarvis(config)
    r = await core.toolbox.run("read_text_file", {"path": 5}, ActionContext("x", Tier.STANDARD))
    assert r.error and "INVALID_INPUT" in r.text
    r = await core.toolbox.run("nope", {}, ActionContext("x", Tier.STANDARD))
    assert r.error
