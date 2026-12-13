"""HTTP API smoke tests through aiohttp's test client."""

import json

import pytest

from jarvis.app import Jarvis
from jarvis.server.http import create_app


@pytest.fixture
async def client(aiohttp_client, config):
    core = Jarvis(config)
    c = await aiohttp_client(create_app(core))
    c.core = core
    return c


def H(token=None, host="127.0.0.1"):
    h = {"Host": host}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


async def test_health_and_auth(client):
    r = await client.get("/api/health", headers=H())
    assert r.status == 200 and (await r.json())["name"] == "JARVIS"
    assert (await client.get("/api/state", headers=H())).status == 401
    assert (await client.get("/api/state", headers=H("bad"))).status == 401
    r = await client.get("/api/state", headers=H(client.core.auth.local_token))
    data = await r.json()
    assert r.status == 200 and data["session"]["local"] and data["config"]["model"] == "claude-opus-5-5"
    assert "Content-Security-Policy" in r.headers


async def test_dns_rebinding_blocked(client):
    r = await client.get("/api/health", headers=H(host="attacker.example"))
    assert r.status == 421
    assert (await client.get("/api/health", headers=H(host="my-pc.tail123.ts.net"))).status == 200


async def test_static_pages(client):
    for path in ("/", "/comms/", "/sw.js", "/manifest.webmanifest", "/static/js/hud.js", "/static/css/hud.css"):
        assert (await client.get(path, headers=H())).status == 200, path
    assert (await client.get("/static/../config.py", headers=H())).status in (403, 404)


async def test_pairing_and_device_restrictions(client):
    local = client.core.auth.local_token
    r = await client.post("/api/pair/start", headers=H(local))
    code = (await r.json())["code"]
    r = await client.post("/api/pair/complete", headers=H(), json={"code": code, "name": "Phone"})
    dev = (await r.json())["token"]
    assert (await client.get("/api/state", headers=H(dev))).status == 200
    # device may not change settings, pair, or see the audit log
    assert (await client.post("/api/settings", headers=H(dev), json={"model": "x"})).status == 403
    assert (await client.post("/api/pair/start", headers=H(dev))).status == 403
    assert (await client.get("/api/audit", headers=H(dev))).status == 403
    # device can engage the kill switch but not release it
    r = await client.post("/api/flags", headers=H(dev), json={"kill_switch": True})
    assert (await r.json())["kill_switch"] is True
    assert client.core.config.get("remote.paused") is True
    assert (await client.get("/api/state", headers=H(dev))).status == 403  # remote now paused
    r = await client.post("/api/flags", headers=H(local), json={"kill_switch": False, "remote_paused": False})
    assert (await r.json()) == {"kill_switch": False, "remote_paused": False, "dnd": False}
    assert (await client.get("/api/state", headers=H(dev))).status == 200


async def test_settings_update(client):
    local = client.core.auth.local_token
    r = await client.post("/api/settings", headers=H(local), json={"changes": {"user_title": "ma'am", "voice.idle_unload_s": "45"}})
    assert r.status == 200
    assert client.core.config.get("user_title") == "ma'am" and client.core.config.get("voice.idle_unload_s") == 45
    r = await client.post("/api/settings", headers=H(local), json={"changes": {"devices": []}})
    assert r.status == 403


async def test_event_socket_requires_auth(client):
    ws = await client.ws_connect("/ws/events", headers=H())
    await ws.send_str(json.dumps({"type": "auth", "token": "wrong"}))
    msg = json.loads((await ws.receive()).data)
    assert msg["type"] == "auth_error"
    ws = await client.ws_connect("/ws/events", headers=H())
    await ws.send_str(json.dumps({"type": "auth", "token": client.core.auth.local_token}))
    msg = json.loads((await ws.receive()).data)
    assert msg["type"] == "hello" and msg["state"]["session"]["local"]
    await ws.close()


async def test_schedules_api(client):
    local = client.core.auth.local_token
    r = await client.post("/api/schedules", headers=H(local), json={"kind": "daily", "at": "09:00", "action": "call", "text": "Stand-up"})
    sid = (await r.json())["schedule"]["id"]
    lst = (await (await client.get("/api/schedules", headers=H(local))).json())["schedules"]
    assert lst[0]["id"] == sid and lst[0]["next"] != "never"
    assert (await client.post("/api/schedules", headers=H(local), json={"kind": "bad"})).status == 400
    assert (await (await client.delete(f"/api/schedules/{sid}", headers=H(local))).json())["ok"]
