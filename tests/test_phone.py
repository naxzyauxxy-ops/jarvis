"""Phone bridge policy, call routing, GSM modem AT handling and HFP state machine (no hardware)."""

import asyncio
import queue

import pytest

from jarvis.comms.calls import CallManager
from jarvis.comms.lines.base import BufferedLeg
from jarvis.comms.lines.bluetooth_hfp import BluetoothHfpTransport
from jarvis.comms.lines.gsm_modem import GsmModemTransport
from jarvis.comms.phone import PhoneBridge, PhoneRinger, format_dial, mask
from jarvis.comms.transports import CallTransport, available_transports, create_transport, register_transport
from jarvis.config import Config
from jarvis.events import EventBus
from jarvis.security.permissions import Tier


class FakeLine(CallTransport):
    kind = "fake"

    def __init__(self, cfg):
        super().__init__(cfg)
        self.dialled = []
        self.started = False

    async def start(self):
        self.started = True

    async def stop(self):
        self.started = False

    async def dial(self, number):
        self.dialled.append(number)
        leg = BufferedLeg("outbound", number, {"hangup": _noop, "answer": _noop})
        self.last_leg = leg
        return leg

    def status(self):
        return {"state": "registered" if self.started else "stopped", "detail": "fake"}


async def _noop(leg, *a):
    return None


register_transport("fake", FakeLine)


class FakeVoice:
    def __init__(self):
        self.users = 0

    async def acquire(self):
        self.users += 1

    def release(self):
        self.users -= 1

    async def synthesize(self, text):
        return b"\x00\x00" * 2400


class FakeBroker:
    kill_switch = False


class FakeApp:
    def __init__(self, config):
        self.config = config
        self.bus = EventBus()
        self.broker = FakeBroker()
        self.voice = FakeVoice()
        self.active_call = None
        self.phone = PhoneBridge(self)
        self.calls = CallManager(config, self.bus, [PhoneRinger(self.phone)], is_killed=lambda: self.broker.kill_switch)


@pytest.fixture
async def app():
    c = Config()
    c.update({"telephony.enabled": True, "telephony.transport": "fake", "telephony.my_number": "+15551234567",
              "telephony.answer_delay_s": 0, "calls.quiet_hours_enabled": False}, editable_only=False)
    a = FakeApp(c)
    sessions = []

    async def fake_session(leg, call, tier, actor):
        sessions.append((call, tier, actor))
        await leg.hangup("test done")

    a.phone._run_session = fake_session
    a.sessions = sessions
    await a.phone.start()
    yield a
    await a.phone.stop()


def _incoming(number):
    leg = BufferedLeg("inbound", number, {})
    leg.rejected = None

    async def answer(lg):
        lg.mark_active()

    async def hangup(lg):
        return None

    leg._controls = {"answer": answer, "hangup": hangup}
    return leg


def test_helpers():
    assert mask("+15551234567") == "+1••••••4567"
    assert format_dial("+1 555 123 4567", "{digits}") == "15551234567"
    assert format_dial("+15551234567", "{e164}") == "+15551234567"
    assert {"sip", "bluetooth_hfp", "gsm_modem", "fake"} <= set(available_transports())
    with pytest.raises(KeyError):
        create_transport("nope", {})


async def test_inbound_stranger_is_rejected_without_answering(app):
    leg = _incoming("+19998887777")
    await app.phone._incoming(leg)
    assert leg.state == "ended" and leg.status_code == 603 and leg.answered_at is None
    assert app.sessions == []


async def test_inbound_with_correct_pin_gets_standard_tier(app):
    app.config.set("telephony.pin", "4242")
    leg = _incoming("15551234567")  # national/E.164 forms match
    task = asyncio.create_task(app.phone._incoming(leg))
    await asyncio.sleep(0.05)
    for d in "4242#":
        leg.dtmf.put_nowait(d)
    await asyncio.wait_for(task, 5)
    assert len(app.sessions) == 1 and app.sessions[0][1] == Tier.STANDARD
    await asyncio.sleep(0)
    assert app.voice.users == 0  # voice engine released -> idle unload countdown starts


async def test_inbound_wrong_pin_hangs_up(app, monkeypatch):
    app.config.set("telephony.pin", "4242")
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep(asyncio.sleep))
    leg = _incoming("+15551234567")
    task = asyncio.create_task(app.phone._incoming(leg))
    for _ in range(3):
        await _real_sleep(0.05)
        for d in "1111#":
            leg.dtmf.put_nowait(d)
    await asyncio.wait_for(task, 5)
    assert app.sessions == [] and leg.state == "ended"


async def test_inbound_without_pin_is_read_only(app):
    leg = _incoming("+15551234567")
    await app.phone._incoming(leg)
    assert app.sessions[0][1] == Tier.READ_ONLY


async def test_inbound_blocked_by_kill_switch_and_busy(app):
    app.broker.kill_switch = True
    leg = _incoming("+15551234567")
    await app.phone._incoming(leg)
    assert leg.status_code == 603
    app.broker.kill_switch = False
    app.active_call = object()
    leg = _incoming("+15551234567")
    await app.phone._incoming(leg)
    assert leg.status_code == 486


async def test_outbound_only_dials_my_number_and_routes_by_config(app):
    line = app.phone.transport
    r = await app.calls.place_call("Task done", briefing="Done.")
    assert r["ok"], r
    assert line.dialled == ["+15551234567"]
    line.last_leg.mark_active()
    await asyncio.sleep(0.05)
    assert app.sessions and app.sessions[0][0].direction == "outbound"
    # no number configured -> the phone ringer is unavailable and nothing is dialled
    app.config.set("telephony.my_number", "")
    r = await app.calls.place_call("Other", reason_key="other", force=True)
    assert not r["ok"] and line.dialled == ["+15551234567"]


async def test_cancel_stops_ringing_cell_when_answered_elsewhere(app):
    line = app.phone.transport
    r = await app.calls.place_call("Ping", briefing="Ping.")
    leg = line.last_leg
    assert leg.state == "calling"
    app.calls.answer(r["call_id"], "local-hud")
    await asyncio.sleep(0.05)
    assert leg.state == "ended" and leg.end_reason == "cancelled"


async def test_route_falls_back_to_app_when_line_down(app):
    class AppRinger:
        name = "ntfy"
        rung = 0

        async def ring(self, call, url, details):
            AppRinger.rung += 1
            return True, "ok"

    app.calls.ringers.append(AppRinger())
    await app.phone.transport.stop()  # line offline
    r = await app.calls.place_call("Alert", briefing="Alert.")
    assert r["ok"] and AppRinger.rung == 1 and app.phone.transport.dialled == []


_real_sleep = asyncio.sleep


def _fast_sleep(orig):
    async def fast(t, *a, **k):
        return await orig(min(t, 0.01), *a, **k)

    return fast


# ----- GSM modem (fake serial port) -------------------------------------------------------
class FakeSerial:
    def __init__(self):
        self.rx = queue.Queue()
        self.written = []
        self.clcc = []  # scripted +CLCC answers

    def readline(self):
        try:
            return self.rx.get(timeout=0.2)
        except queue.Empty:
            return b""

    def write(self, data):
        cmd = data.decode().strip()
        self.written.append(cmd)
        if cmd == "AT+COPS?":
            self.push('+COPS: 0,0,"TestNet"', "OK")
        elif cmd == "AT+CLCC":
            self.push(*(self.clcc.pop(0) if self.clcc else []), "OK")
        elif cmd.startswith("ATD"):
            self.push("OK")
        else:
            self.push("OK")

    def push(self, *lines):
        for line in lines:
            self.rx.put((line + "\r\n").encode())

    def close(self):
        pass


async def test_gsm_modem_outbound_and_inbound(monkeypatch):
    ser = FakeSerial()
    t = GsmModemTransport({"port": "COM9", "audio": "none"})
    t.open_serial = lambda port, baud: ser
    monkeypatch.setattr(GsmModemTransport, "_start_audio", lambda self, leg: None)
    await t.start()
    assert t.status()["state"] == "ready" and "TestNet" in t.status()["detail"]
    assert "AT+CLIP=1" in ser.written
    # outbound: dialling, alerting, then active
    ser.clcc = [['+CLCC: 1,0,2,0,0,"+15551234567",145'], ['+CLCC: 1,0,3,0,0,"+15551234567",145'],
                ['+CLCC: 1,0,0,0,0,"+15551234567",145']]
    leg = await t.dial("+15551234567")
    assert "ATD+15551234567;" in ser.written
    await asyncio.wait_for(leg.answered.wait(), 6)
    assert leg.state == "active"
    ser.push("+RXDTMF: 7")
    assert await asyncio.wait_for(leg.dtmf.get(), 2) == "7"
    ser.push("NO CARRIER")
    await asyncio.wait_for(leg.ended.wait(), 2)
    # inbound with caller ID
    got = asyncio.Queue()

    async def on_incoming(lg):
        await got.put(lg)

    t.on_incoming = on_incoming
    ser.push("RING", '+CLIP: "+15551234567",145,"",0,"",0')
    inc = await asyncio.wait_for(got.get(), 3)
    assert inc.direction == "inbound" and inc.remote_number == "+15551234567"
    await inc.answer()
    assert "ATA" in ser.written and inc.state == "active"
    await inc.hangup()
    assert "AT+CHUP" in ser.written
    await t.stop()


# ----- Bluetooth HFP phone (adb watcher lines) ------------------------------------------------
async def test_hfp_state_machine(monkeypatch):
    t = BluetoothHfpTransport({"adb_path": ""})
    monkeypatch.setattr(BluetoothHfpTransport, "_activate", lambda self, leg: leg.mark_active())
    offered = []

    async def on_incoming(leg):
        offered.append(leg)

    t.on_incoming = on_incoming
    t.on_state_line("STATE mCallState=1 mCallIncomingNumber=+15551234567")
    await asyncio.sleep(0)
    assert offered and offered[0].remote_number == "+15551234567"
    t.on_state_line("STATE mCallState=2 mCallIncomingNumber=+15551234567")
    assert offered[0].state == "active"
    t.on_state_line("STATE mCallState=0 mCallIncomingNumber=")
    assert offered[0].state == "ended"
    # outbound with precise call state: alerting (4) does not count as answered, active (1) does
    leg = BufferedLeg("outbound", "+15551234567", {})
    t.leg = leg
    t.on_state_line("STATE mCallState=2 Foreground call state: 3")
    assert leg.state == "calling"
    t.on_state_line("STATE mCallState=2 Foreground call state: 4")
    assert leg.state == "ringing"
    t.on_state_line("STATE mCallState=2 Foreground call state: 1")
    assert leg.state == "active"
    t.on_state_line("STATE mCallState=0 Foreground call state: 0")
    assert leg.state == "ended" and leg.end_reason == "call ended"
