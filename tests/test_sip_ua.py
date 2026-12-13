"""SIP user agent against an in-process fake trunk (UDP on localhost): auth, calls, DTMF, security."""

import asyncio
import hashlib
import socket
import struct

import pytest

from jarvis.comms.sip import digest, sdp
from jarvis.comms.sip.message import SipMessage, parse, uri_hostport, uri_of
from jarvis.comms.sip.rtp import parse_rtp
from jarvis.comms.sip.ua import SipSettings, SipUserAgent

USER, PASS, REALM = "jarvis", "pw123", "trunk.test"


def _md5(s):
    return hashlib.md5(s.encode()).hexdigest()


def _check_auth(hdr: str, method: str) -> bool:
    f = digest.parse_challenge(hdr)
    ha1, ha2 = _md5(f"{USER}:{REALM}:{PASS}"), _md5(f"{method}:{f['uri']}")
    want = _md5(f"{ha1}:{f['nonce']}:{f['nc']}:{f['cnonce']}:auth:{ha2}") if f.get("qop") else _md5(f"{ha1}:{f['nonce']}:{ha2}")
    return f.get("response") == want


class FakeTrunk(asyncio.DatagramProtocol):
    def __init__(self):
        self.transport = None
        self.requests: list[SipMessage] = []
        self.responses: list[SipMessage] = []
        self.contact = None
        self.rtp_sock = None
        self.answer_invites = True

    def connection_made(self, transport):
        self.transport = transport

    @property
    def port(self):
        return self.transport.get_extra_info("sockname")[1]

    def reply(self, req, status, addr, extra=(), body=b"", to_tag="trk1"):
        r = SipMessage(status=status)
        for v in req.get_all("via"):
            r.add("Via", v + (f";received={addr[0]}" if v == req.top_via else ""))
        r.add("From", req.get("from"))
        to = req.get("to")
        r.add("To", to if "tag=" in to or status == 100 else f"{to};tag={to_tag}")
        r.add("Call-ID", req.call_id)
        r.add("CSeq", req.get("cseq"))
        for k, v in extra:
            r.add(k, v)
        if body:
            r.add("Content-Type", "application/sdp")
        r.body = body
        self.transport.sendto(r.encode(), addr)

    def datagram_received(self, data, addr):
        if not data.strip():
            return
        m = parse(data)
        if not m.is_request:
            self.responses.append(m)
            return
        self.requests.append(m)
        if m.method == "REGISTER":
            if not m.get("authorization"):
                self.reply(m, 401, addr, [("WWW-Authenticate", f'Digest realm="{REALM}", nonce="n1", qop="auth"')])
            elif _check_auth(m.get("authorization"), "REGISTER"):
                self.contact = uri_of(m.get("contact"))
                self.reply(m, 200, addr, [("Contact", f"<{self.contact}>;expires=60")])
            else:
                self.reply(m, 403, addr)
        elif m.method == "INVITE":
            if not m.get("proxy-authorization"):
                self.reply(m, 407, addr, [("Proxy-Authenticate", f'Digest realm="{REALM}", nonce="n2"')])
                return
            if not _check_auth(m.get("proxy-authorization"), "INVITE"):
                self.reply(m, 403, addr)
                return
            self.reply(m, 100, addr)
            self.reply(m, 180, addr)
            if self.answer_invites:
                offer = sdp.parse(m.body.decode())
                body = sdp.build("127.0.0.1", self.rtp_sock.getsockname()[1], [(0, "pcmu")]).encode()
                self.offer = offer
                self.reply(m, 200, addr, [("Contact", f"<sip:gw@127.0.0.1:{self.port}>")], body)
        elif m.method in ("BYE", "CANCEL"):
            self.reply(m, 200, addr)
            if m.method == "CANCEL":
                inv = next(r for r in self.requests if r.method == "INVITE" and r.branch == m.branch)
                self.reply(inv, 487, addr)


@pytest.fixture
async def trunk():
    loop = asyncio.get_running_loop()
    tr, proto = await loop.create_datagram_endpoint(FakeTrunk, local_addr=("127.0.0.1", 0))
    proto.rtp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    proto.rtp_sock.bind(("127.0.0.1", 0))
    proto.rtp_sock.setblocking(False)
    yield proto
    tr.close()
    proto.rtp_sock.close()


async def _until(pred, timeout=5.0):
    for _ in range(int(timeout / 0.02)):
        if pred():
            return True
        await asyncio.sleep(0.02)
    return False


def _ua(trunk, **kw):
    return SipUserAgent(SipSettings(server="127.0.0.1", port=trunk.port, username=USER, password=PASS,
                                    domain=REALM, keepalive_s=0, **kw))


async def test_register_digest_and_unregister(trunk):
    ua = _ua(trunk)
    await ua.start()
    assert await _until(lambda: ua.registration["state"] == "registered")
    regs = [r for r in trunk.requests if r.method == "REGISTER"]
    assert len(regs) == 2 and not regs[0].get("authorization") and regs[1].get("authorization")
    assert regs[0].call_id == regs[1].call_id and regs[1].cseq[0] == regs[0].cseq[0] + 1
    assert ua.contact_user in trunk.contact
    await ua.stop()
    assert [r for r in trunk.requests if r.method == "REGISTER"][-1].get("expires") == "0"


async def test_wrong_password_fails(trunk):
    ua = SipUserAgent(SipSettings(server="127.0.0.1", port=trunk.port, username=USER, password="nope", domain=REALM))
    await ua.start()
    assert await _until(lambda: ua.registration["state"] == "failed")
    assert "403" in ua.registration["reason"] or "401" in ua.registration["reason"]
    await ua.stop()


async def test_outbound_call_with_proxy_auth_rtp_and_bye(trunk):
    ua = _ua(trunk)
    await ua.start()
    assert await _until(lambda: ua.registration["state"] == "registered")
    call = await ua.dial("+15551234567")
    await asyncio.wait_for(call.answered.wait(), 5)
    assert call.state == "active" and call.codec == (0, "pcmu")
    invites = [r for r in trunk.requests if r.method == "INVITE"]
    assert invites[0].uri == f"sip:+15551234567@{REALM}" and invites[1].get("proxy-authorization")
    assert any(r.method == "ACK" for r in trunk.requests)  # ACK for the 407 and for the 200
    # media: Jarvis -> trunk
    call.play(b"\x10\x00" * 1600)
    loop = asyncio.get_running_loop()
    data, src = await asyncio.wait_for(loop.sock_recvfrom(trunk.rtp_sock, 2048), 3)
    pkt = parse_rtp(data)
    assert pkt is not None and pkt[0] == 0 and len(pkt[5]) == 160
    assert src[1] == trunk.offer.port  # symmetric RTP: sent from the port we advertised
    # media: trunk -> Jarvis, plus an RFC 4733 DTMF digit
    got = bytearray()
    call.set_audio_handler(got.extend)
    trunk.rtp_sock.sendto(struct.pack("!BBHII", 0x80, 0, 1, 160, 7) + b"\x00" * 160, src)
    for i in range(3):  # end packets repeated, as real gateways do
        trunk.rtp_sock.sendto(struct.pack("!BBHII", 0x80, 101, 2 + i, 320, 7) + bytes([5, 0x80 | 10, 0, 160]), src)
    assert await _until(lambda: len(got) >= 320)
    assert await asyncio.wait_for(call.dtmf.get(), 2) == "5"
    assert call.dtmf.empty()  # repeated end packets count once
    await call.hangup()
    assert call.state == "ended"
    bye = [r for r in trunk.requests if r.method == "BYE"][-1]
    assert bye.to_tag == "trk1" and bye.uri == f"sip:gw@127.0.0.1:{trunk.port}"
    await ua.stop()


async def test_cancel_while_ringing(trunk):
    trunk.answer_invites = False
    ua = _ua(trunk)
    await ua.start()
    assert await _until(lambda: ua.registration["state"] == "registered")
    call = await ua.dial("+15551234567")
    assert await _until(lambda: call.state == "ringing")
    await call.hangup("no answer")
    assert call.state == "ended" and call.status_code == 487
    assert any(r.method == "CANCEL" for r in trunk.requests)
    await ua.stop()


def _invite_to(contact: str, from_number: str, rtp_port: int, call_id="in-1", branch="z9hG4bKin1") -> bytes:
    m = SipMessage(method="INVITE", uri=contact)
    m.add("Via", f"SIP/2.0/UDP 127.0.0.1:5999;branch={branch}")
    m.add("From", f"<sip:{from_number}@{REALM}>;tag=caller1")
    m.add("To", f"<sip:{USER}@{REALM}>")
    m.add("Call-ID", call_id)
    m.add("CSeq", "1 INVITE")
    m.add("Contact", "<sip:caller@127.0.0.1:5999>")
    m.add("Content-Type", "application/sdp")
    m.body = sdp.build("127.0.0.1", rtp_port, [(0, "pcmu")]).encode()
    return m.encode()


async def test_inbound_call_answer_and_remote_bye(trunk):
    calls = asyncio.Queue()

    async def on_incoming(call, req):
        await calls.put(call)

    ua = SipUserAgent(SipSettings(server="127.0.0.1", port=trunk.port, username=USER, password=PASS, domain=REALM,
                                  keepalive_s=0), on_incoming=on_incoming)
    await ua.start()
    assert await _until(lambda: ua.registration["state"] == "registered")
    host, port = uri_hostport(trunk.contact)
    trunk.transport.sendto(_invite_to(trunk.contact, "+15551234567", trunk.rtp_sock.getsockname()[1]), ("127.0.0.1", port))
    call = await asyncio.wait_for(calls.get(), 3)
    assert call.direction == "inbound" and call.remote_number == "+15551234567" and call.state == "incoming"
    await call.ring()
    await call.answer()
    assert await _until(lambda: any(r.status == 200 for r in trunk.responses))
    ok = next(r for r in trunk.responses if r.status == 200)
    assert sdp.parse(ok.body.decode()).port == call.rtp.local_port and ok.to_tag == call.local_tag
    assert [r.status for r in trunk.responses][:3] == [100, 180, 200]
    # trunk ACKs, then hangs up
    ack = SipMessage(method="ACK", uri=uri_of(ok.get("contact")))
    for h in ("via", "from", "to", "call-id"):
        ack.add(h, ok.get(h))
    ack.add("CSeq", "1 ACK")
    trunk.transport.sendto(ack.encode(), ("127.0.0.1", port))
    bye = SipMessage(method="BYE", uri=uri_of(ok.get("contact")))
    bye.add("Via", "SIP/2.0/UDP 127.0.0.1:5999;branch=z9hG4bKbye1")
    bye.add("From", ok.get("from"))  # the caller hangs up: its own tag in From, ours in To
    bye.add("To", ok.get("to"))
    bye.add("Call-ID", "in-1")
    bye.add("CSeq", "2 BYE")
    trunk.transport.sendto(bye.encode(), ("127.0.0.1", port))
    await asyncio.wait_for(call.ended.wait(), 3)
    assert call.end_reason == "remote hung up"
    await ua.stop()


async def test_untrusted_sources_are_ignored(trunk):
    calls = []

    async def on_incoming(call, req):
        calls.append(call)

    ua = SipUserAgent(SipSettings(server="127.0.0.1", port=trunk.port, username=USER, password=PASS, domain=REALM,
                                  keepalive_s=0), on_incoming=on_incoming)
    await ua.start()
    assert await _until(lambda: ua.registration["state"] == "registered")
    _, port = uri_hostport(trunk.contact)
    scanner = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        scanner.bind(("127.0.0.2", 0))
    except OSError:
        pytest.skip("127.0.0.2 not available on this OS")
    scanner.settimeout(0.6)
    # a scanner guessing a common user name gets no answer at all
    scanner.sendto(_invite_to(f"sip:100@127.0.0.1:{port}", "+15550000000", 40000, "scan-1", "z9hG4bKs1"), ("127.0.0.1", port))
    with pytest.raises(OSError):
        scanner.recvfrom(4096)
    assert calls == []
    # ...but the unguessable Contact user is accepted even from another address (carrier edge proxies)
    scanner.sendto(_invite_to(trunk.contact, "+15551234567", 40000, "edge-1", "z9hG4bKe1"), ("127.0.0.1", port))
    assert await _until(lambda: len(calls) == 1)
    scanner.close()
    await ua.stop()
