"""HTTP + WebSocket server. Bound to 127.0.0.1 only; reach it remotely through Tailscale Serve.

Security layers:
  * Host-header allowlist (defeats DNS-rebinding from malicious web pages)
  * Bearer-token auth on every /api route and first-message auth on WebSockets
  * Local-only routes for settings, pairing, devices, Tailscale and kill-switch release
  * Strict CSP and no CORS
  * Every mutating request is written to the audit log
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING

from aiohttp import WSMsgType, web

from .. import __version__, audit, paths
from ..brain.claude import BrainUnavailable
from ..comms.channels import WebSocketChannel
from ..security.auth import AuthError, Session
from ..security.permissions import ActionContext, PermissionDenied
from ..voice.session import CallSession

if TYPE_CHECKING:
    from ..app import Jarvis

log = logging.getLogger(__name__)
SESSION_KEY = getattr(web, "RequestKey", web.AppKey)("session", Session)
CORE_KEY = web.AppKey("core", object)

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self' ws: wss:; media-src 'self' blob:; worker-src 'self' blob:; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'none'")
PUBLIC_PATHS = {"/api/health", "/api/pair/complete"}


def core_of(request: web.Request) -> Jarvis:
    return request.app[CORE_KEY]  # type: ignore[return-value]


def actor_meta(request: web.Request) -> dict:
    return {
        "ip": request.headers.get("X-Forwarded-For", request.remote),
        "ts_user": request.headers.get("Tailscale-User-Login"),
    }


def allowed_host(core: Jarvis, host: str) -> bool:
    h = (host or "").split(":")[0].lower().strip("[]")
    if h in {"127.0.0.1", "localhost", "::1"}:
        return True
    if h.endswith(".ts.net"):
        return True
    public = (core.config.get("remote.public_url") or "").lower()
    return bool(public) and h == public.split("://")[-1].split("/")[0].split(":")[0]


@web.middleware
async def security_mw(request: web.Request, handler):
    core = core_of(request)
    if not allowed_host(core, request.host):
        return web.Response(status=421, text="Misdirected request")
    if request.path.startswith("/api/") and request.path not in PUBLIC_PATHS:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        try:
            request[SESSION_KEY] = core.auth.authenticate(token)
        except AuthError as e:
            audit.record("auth_failed", "unknown", path=request.path, reason=str(e), **actor_meta(request))
            return web.json_response({"error": str(e)}, status=e.status)
    try:
        resp = await handler(request)
    except (PermissionDenied, PermissionError) as e:
        resp = web.json_response({"error": str(e)}, status=403)
    except (ValueError, KeyError) as e:
        resp = web.json_response({"error": str(e)}, status=400)
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Permissions-Policy"] = "microphone=(self), camera=(), geolocation=()"
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def require_local(request: web.Request) -> Session:
    s = request[SESSION_KEY]
    if not s.is_local:
        raise PermissionDenied("This action is only available from the desktop HUD.")
    return s


async def body(request: web.Request) -> dict:
    if not request.can_read_body:
        return {}
    try:
        data = await request.json()
    except json.JSONDecodeError:
        raise ValueError("invalid JSON body") from None
    if not isinstance(data, dict):
        raise ValueError("JSON body must be an object")
    return data


def ctx_for(core: Jarvis, s: Session, channel: str) -> ActionContext:
    return ActionContext(actor=s.actor, max_tier=s.max_tier, channel=channel,
                         can_approve_elevated=s.is_local or bool(core.config.get("remote.remote_can_approve_elevated")))


# ---------------------------------------------------------------- static
def static_file(name: str, content_type: str | None = None):
    async def handler(request: web.Request):
        path = paths.web_dir() / name
        resp = web.FileResponse(path)
        if content_type:
            resp.content_type = content_type
        if name == "sw.js":
            resp.headers["Service-Worker-Allowed"] = "/"
            resp.headers["Cache-Control"] = "no-cache"
        return resp
    return handler


# ---------------------------------------------------------------- api
async def health(request):
    return web.json_response({"ok": True, "name": "JARVIS", "version": __version__})


async def get_state(request):
    core = core_of(request)
    return web.json_response(core.snapshot(request[SESSION_KEY]))


async def chat(request):
    core = core_of(request)
    s = request[SESSION_KEY]
    data = await body(request)
    text = str(data.get("text", "")).strip()
    if not text:
        raise ValueError("text is required")
    if core.broker.kill_switch:
        raise PermissionDenied("Kill switch engaged.")
    audit.record("chat", s.actor, text=text, **actor_meta(request))
    channel = f"hud:{s.device_id or 'local'}"
    msg_id = data.get("id") or ""

    def on_text(t: str) -> None:
        core.bus.publish("chat_delta", channel=channel, id=msg_id, text=t)

    core.bus.publish("state_hint", state="processing")
    try:
        reply = await core.brain.ask(channel, text, ctx_for(core, s, "hud"), on_text=on_text)
    except BrainUnavailable as e:
        reply = str(e)
        core.bus.publish("chat_delta", channel=channel, id=msg_id, text=reply)
    finally:
        core.bus.publish("state_hint", state="standby")
    core.bus.publish("chat_done", channel=channel, id=msg_id, text=reply)
    return web.json_response({"reply": reply})


async def chat_reset(request):
    core = core_of(request)
    s = request[SESSION_KEY]
    core.brain.reset(f"hud:{s.device_id or 'local'}")
    return web.json_response({"ok": True})


async def update_settings(request):
    core = core_of(request)
    s = require_local(request)
    data = await body(request)
    changes = data.get("changes", data)
    applied = core.apply_settings(changes)
    audit.record("settings", s.actor, keys=sorted(applied))
    return web.json_response({"ok": True, "applied": sorted(applied), "config": core.config.public_view()})


async def set_flags(request):
    core = core_of(request)
    s = request[SESSION_KEY]
    data = await body(request)
    result = await core.set_flags(s, data)
    return web.json_response(result)


async def calls_test(request):
    core = core_of(request)
    s = request[SESSION_KEY]
    audit.record("call_test", s.actor)
    r = await core.calls.place_call("This is a test call from your console.", reason_key="test",
                                    briefing="Test call, as requested. Uplink is stable and all systems are nominal.",
                                    force=True, only=tuple(x.name for x in core.calls.ringers if x.name != "phone"))
    return web.json_response(r)


async def telephony_status(request):
    return web.json_response(core_of(request).phone.status())


async def telephony_test(request):
    """HUD "Call my cell now (test)": dials telephony.my_number through the active carrier."""
    core = core_of(request)
    s = request[SESSION_KEY]
    audit.record("phone_test", s.actor, **actor_meta(request))
    return web.json_response(await core.phone.test_call())


async def telephony_hangup(request):
    core = core_of(request)
    s = request[SESSION_KEY]
    audit.record("phone_hangup", s.actor)
    return web.json_response({"ok": await core.phone.hangup()})


async def telephony_restart(request):
    core = core_of(request)
    s = require_local(request)
    audit.record("phone_restart", s.actor)
    await core.phone.start()
    return web.json_response(core.phone.status())


async def telephony_audio_devices(request):
    require_local(request)
    from ..comms.lines.audio_device import list_devices

    return web.json_response({"devices": await asyncio.get_running_loop().run_in_executor(None, list_devices)})


async def calls_decline(request):
    core = core_of(request)
    s = request[SESSION_KEY]
    return web.json_response({"ok": core.calls.decline(request.match_info["id"], s.actor)})


async def tasks_cc(request):
    core = core_of(request)
    s = request[SESSION_KEY]
    data = await body(request)
    ctx = ctx_for(core, s, "hud")
    await core.broker.check(ctx, core.toolbox.tools["start_claude_code"].tier(data), "start Claude Code")
    task = await core.tasks.submit_claude_code(str(data.get("task", "")).strip() or _missing("task"),
                                               data.get("workspace") or None, s.actor, data.get("title"))
    return web.json_response({"task": task.public()})


def _missing(name: str):
    raise ValueError(f"{name} is required")


async def task_detail(request):
    core = core_of(request)
    t = core.tasks.get(request.match_info["id"])
    if not t:
        raise web.HTTPNotFound()
    return web.json_response({"task": t.public(with_log=True)})


async def task_cancel(request):
    core = core_of(request)
    s = request[SESSION_KEY]
    audit.record("task_cancel", s.actor, task=request.match_info["id"])
    return web.json_response({"ok": core.tasks.cancel(request.match_info["id"])})


async def approval(request):
    core = core_of(request)
    s = request[SESSION_KEY]
    data = await body(request)
    approve = bool(data.get("approve"))
    can = s.is_local or bool(core.config.get("remote.remote_can_approve_elevated"))
    ok = core.broker.resolve(request.match_info["id"], approve, can_approve_elevated=can)
    audit.record("approval", s.actor, id=request.match_info["id"], approve=approve, ok=ok)
    return web.json_response({"ok": ok})


async def pair_start(request):
    core = core_of(request)
    s = require_local(request)
    audit.record("pair_start", s.actor)
    info = core.auth.start_pairing()
    info["url"] = (core.config.get("remote.public_url") or "").rstrip("/") + "/comms/"
    return web.json_response(info)


async def pair_complete(request):
    core = core_of(request)
    data = await body(request)
    try:
        res = core.auth.complete_pairing(str(data.get("code", "")), str(data.get("name", "Phone")))
    except AuthError as e:
        audit.record("pair_failed", "unknown", reason=str(e), **actor_meta(request))
        return web.json_response({"error": str(e)}, status=e.status)
    audit.record("pair_complete", f"device:{res['name']}", device=res["device_id"], **actor_meta(request))
    core.bus.publish("devices", devices=core.auth.list_devices())
    return web.json_response(res)


async def devices_list(request):
    require_local(request)
    return web.json_response({"devices": core_of(request).auth.list_devices()})


async def device_revoke(request):
    core = core_of(request)
    s = require_local(request)
    ok = core.auth.revoke_device(request.match_info["id"])
    audit.record("device_revoke", s.actor, device=request.match_info["id"], ok=ok)
    await core.close_device_sockets(request.match_info["id"])
    core.bus.publish("devices", devices=core.auth.list_devices())
    return web.json_response({"ok": ok})


async def tailscale_status(request):
    require_local(request)
    from ..system import tailscale

    return web.json_response(await tailscale.status())


async def tailscale_serve(request):
    core = core_of(request)
    s = require_local(request)
    data = await body(request)
    from ..system import tailscale

    if data.get("enable"):
        ok, out = await tailscale.serve_on(int(core.config.get("server.port")))
        st = await tailscale.status()
        if ok and st.get("url") and not core.config.get("remote.public_url"):
            core.config.set("remote.public_url", st["url"])
    else:
        ok, out = await tailscale.serve_off()
    audit.record("tailscale_serve", s.actor, enable=bool(data.get("enable")), ok=ok)
    return web.json_response({"ok": ok, "output": out, "status": await tailscale.status()})


async def schedules_list(request):
    return web.json_response({"schedules": core_of(request).scheduler.snapshot()})


async def schedules_add(request):
    core = core_of(request)
    s = request[SESSION_KEY]
    data = await body(request)
    if data.get("action") == "claude_code" and not s.is_local and s.max_tier < 1:
        raise PermissionDenied("Not permitted.")
    entry = core.scheduler.add(data)
    audit.record("schedule_add", s.actor, entry=entry)
    return web.json_response({"schedule": entry})


async def schedules_delete(request):
    core = core_of(request)
    s = request[SESSION_KEY]
    ok = core.scheduler.remove(request.match_info["id"])
    audit.record("schedule_remove", s.actor, id=request.match_info["id"], ok=ok)
    return web.json_response({"ok": ok})


async def audit_tail(request):
    require_local(request)
    return web.json_response({"entries": audit.tail(200)})


async def claude_code_check(request):
    require_local(request)
    from ..tasks.claude_code import find_cli

    core = core_of(request)
    cli = find_cli(core.config.get("claude_code.cli_path", ""))
    version = ""
    if cli:
        try:
            proc = await asyncio.create_subprocess_exec(cli, "--version", stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.STDOUT, creationflags=0x08000000 if __import__("sys").platform == "win32" else 0)
            out, _ = await asyncio.wait_for(proc.communicate(), 20)
            version = out.decode(errors="replace").strip()
        except Exception as e:  # noqa: BLE001
            version = f"error: {e}"
    return web.json_response({"cli": cli, "version": version})


async def voice_preload(request):
    """Warm the voice worker (e.g. on push-to-talk hover) and fill the phrase cache."""
    core = core_of(request)
    await core.voice.acquire()
    try:
        made = await core.voice.warm_phrases()
    finally:
        core.voice.release()
    return web.json_response({"ok": True, "cached": made, "voice": core.voice.snapshot()})


async def instance_show(request):
    if request.headers.get("X-Jarvis-Instance") != "1" or request.remote not in ("127.0.0.1", "::1"):
        raise web.HTTPForbidden()
    core_of(request).open_hud()
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- websockets
async def _ws_auth(core: Jarvis, ws: web.WebSocketResponse, request) -> Session | None:
    try:
        msg = await asyncio.wait_for(ws.receive(), 10)
        data = json.loads(msg.data) if msg.type == WSMsgType.TEXT else {}
        s = core.auth.authenticate(data.get("token") if data.get("type") == "auth" else None)
        return s
    except (TimeoutError, json.JSONDecodeError, AuthError, TypeError) as e:
        audit.record("ws_auth_failed", "unknown", path=request.path, reason=str(e), **actor_meta(request))
        await ws.send_str(json.dumps({"type": "auth_error", "message": str(e) or "authentication failed"}))
        await ws.close()
        return None


async def ws_events(request):
    core = core_of(request)
    ws = web.WebSocketResponse(heartbeat=25, max_msg_size=64 * 1024)
    await ws.prepare(request)
    s = await _ws_auth(core, ws, request)
    if not s:
        return ws
    q = core.bus.subscribe()
    core.ws_clients[ws] = s
    await ws.send_str(json.dumps({"type": "hello", "state": core.snapshot(s)}, default=str))

    async def pump():
        while not ws.closed:
            ev = await q.get()
            try:
                await ws.send_str(json.dumps(ev, default=str))
            except ConnectionResetError:
                return

    pump_task = asyncio.create_task(pump())
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except json.JSONDecodeError:
                continue
            if data.get("type") == "telemetry":
                (core.telemetry.subscribe if data.get("on") else core.telemetry.unsubscribe)(ws)
    finally:
        pump_task.cancel()
        core.telemetry.unsubscribe(ws)
        core.bus.unsubscribe(q)
        core.ws_clients.pop(ws, None)
    return ws


async def ws_voice(request):
    core = core_of(request)
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1024 * 1024)
    await ws.prepare(request)
    s = await _ws_auth(core, ws, request)
    if not s:
        return ws
    try:
        msg = await asyncio.wait_for(ws.receive(), 15)
        start = json.loads(msg.data) if msg.type == WSMsgType.TEXT else {}
    except (TimeoutError, json.JSONDecodeError):
        await ws.close()
        return ws
    if core.broker.kill_switch:
        await ws.send_str(json.dumps({"type": "error", "message": "Kill switch engaged."}))
        await ws.close()
        return ws
    if core.active_call is not None or core.phone.legs:
        await ws.send_str(json.dumps({"type": "error", "message": "Jarvis is already on a call."}))
        await ws.close()
        return ws
    call_id = start.get("call")
    call = core.calls.answer(call_id, s.actor) if call_id else core.calls.start_inbound(s.actor)
    if call is None:
        call = core.calls.start_inbound(s.actor)
    audit.record("voice_session_start", s.actor, call=call.id, direction=call.direction, **actor_meta(request))
    transport = WebSocketChannel(ws)
    session = CallSession(core, transport, call, ctx_for(core, s, "voice"), mode=start.get("mode", "vad"))
    core.active_call = session
    core.voice_sockets[ws] = s
    runner = asyncio.create_task(session.run())
    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                session.push_audio(msg.data)
            elif msg.type == WSMsgType.TEXT:
                try:
                    await session.handle_control(json.loads(msg.data))
                except json.JSONDecodeError:
                    pass
            if session._closed:
                break
    finally:
        await session.close("connection closed")
        runner.cancel()
        core.active_call = None
        core.voice_sockets.pop(ws, None)
        audit.record("voice_session_end", s.actor, call=call.id)
    return ws


async def _redirect_comms(request):
    raise web.HTTPFound("/comms/")


def create_app(core: Jarvis) -> web.Application:
    app = web.Application(middlewares=[security_mw], client_max_size=2 * 1024 * 1024)
    app[CORE_KEY] = core
    r = app.router
    r.add_get("/", static_file("index.html"))
    r.add_get("/comms/", static_file("comms.html"))
    r.add_get("/comms", _redirect_comms)
    r.add_get("/sw.js", static_file("sw.js", "application/javascript"))
    r.add_get("/manifest.webmanifest", static_file("manifest.webmanifest", "application/manifest+json"))
    r.add_static("/static/", paths.web_dir(), show_index=False, follow_symlinks=False)
    r.add_get("/api/health", health)
    r.add_get("/api/state", get_state)
    r.add_post("/api/chat", chat)
    r.add_post("/api/chat/reset", chat_reset)
    r.add_post("/api/settings", update_settings)
    r.add_post("/api/flags", set_flags)
    r.add_post("/api/calls/test", calls_test)
    r.add_post("/api/calls/{id}/decline", calls_decline)
    r.add_get("/api/telephony", telephony_status)
    r.add_post("/api/telephony/test", telephony_test)
    r.add_post("/api/telephony/hangup", telephony_hangup)
    r.add_post("/api/telephony/restart", telephony_restart)
    r.add_get("/api/telephony/audio-devices", telephony_audio_devices)
    r.add_post("/api/tasks/claude-code", tasks_cc)
    r.add_get("/api/tasks/{id}", task_detail)
    r.add_post("/api/tasks/{id}/cancel", task_cancel)
    r.add_post("/api/approvals/{id}", approval)
    r.add_post("/api/pair/start", pair_start)
    r.add_post("/api/pair/complete", pair_complete)
    r.add_get("/api/devices", devices_list)
    r.add_delete("/api/devices/{id}", device_revoke)
    r.add_get("/api/tailscale", tailscale_status)
    r.add_post("/api/tailscale/serve", tailscale_serve)
    r.add_get("/api/schedules", schedules_list)
    r.add_post("/api/schedules", schedules_add)
    r.add_delete("/api/schedules/{id}", schedules_delete)
    r.add_get("/api/audit", audit_tail)
    r.add_get("/api/claude-code/check", claude_code_check)
    r.add_post("/api/voice/preload", voice_preload)
    r.add_post("/api/instance/show", instance_show)
    r.add_get("/ws/events", ws_events)
    r.add_get("/ws/voice", ws_voice)
    return app
