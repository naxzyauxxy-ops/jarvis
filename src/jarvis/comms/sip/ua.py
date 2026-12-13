"""SIP user agent for pay-as-you-go trunks: registration, outbound and inbound calls.

Scope is deliberately the subset real trunks need (Telnyx, VoIP.ms, Zadarma,
Twilio SIP, Asterisk/FreePBX, …): RFC 3261 transactions with UDP retransmission
timers, digest auth on any request, loose routing via Record-Route, CANCEL,
re-INVITE/UPDATE refreshes, OPTIONS pings, DTMF via RFC 4733 or SIP INFO,
NAT traversal with rport/received + keep-alives, and UDP, TCP or TLS signalling.

Security: inbound requests are only accepted from the trunk's resolved IPs, any
extra `trusted_ips`, or when addressed to our unguessable random Contact user,
so SIP scanners hitting an open NAT mapping are silently ignored.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import random
import secrets
import socket
import ssl
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ..transports import CallLeg
from . import sdp
from .digest import DigestState
from .message import (
    ALLOW,
    SipMessage,
    caller_number,
    frame_length,
    new_branch,
    new_tag,
    param,
    parse,
    uri_of,
    uri_user,
)
from .rtp import RtpSession

log = logging.getLogger(__name__)

T1, T2, T_TIMEOUT = 0.5, 4.0, 32.0
TIMER_C = 180.0
USER_AGENT = "JARVIS-SIP/1.1"
CODEC_PT = {"pcmu": 0, "pcma": 8}


@dataclass
class SipSettings:
    server: str
    username: str = ""
    password: str = ""
    port: int = 0                       # 0 = 5060 (udp/tcp) or 5061 (tls)
    transport: str = "udp"              # udp | tcp | tls
    auth_username: str = ""             # defaults to username
    domain: str = ""                    # SIP domain / realm for AOR; defaults to server
    from_user: str = ""                 # user part presented on outbound calls; defaults to username
    display_name: str = "J.A.R.V.I.S."
    register: bool = True
    expires: int = 300
    codecs: list[str] = field(default_factory=lambda: ["pcmu", "pcma"])
    rtp_port_min: int = 10000
    rtp_port_max: int = 20000
    local_port: int = 0
    keepalive_s: int = 25
    trusted_ips: list[str] = field(default_factory=list)
    public_ip: str = ""                 # advertise this address instead of auto-detecting
    tls_verify: bool = True

    def __post_init__(self):
        self.transport = (self.transport or "udp").lower()
        if not self.port:
            self.port = 5061 if self.transport == "tls" else 5060
        self.domain = self.domain or self.server
        self.auth_username = self.auth_username or self.username
        self.from_user = self.from_user or self.username or "jarvis"


class SipError(Exception):
    pass


# =====================================================================
class SipCall(CallLeg):
    """One SIP dialog plus its RTP stream."""

    def __init__(self, ua: SipUserAgent, direction: str, remote_number: str):
        self.ua = ua
        self.id = secrets.token_hex(6)
        self.direction = direction
        self.remote_number = remote_number
        self.state = "init"              # calling | ringing | incoming | active | ended
        self.end_reason = ""
        self.status_code = 0
        self.created = time.time()
        self.answered_at: float | None = None
        self.answered = asyncio.Event()
        self.ended = asyncio.Event()
        self.acked = asyncio.Event()
        self.dtmf: asyncio.Queue[str] = asyncio.Queue()
        self.rtp = RtpSession(ua.s.rtp_port_min, ua.s.rtp_port_max)
        self.rtp.on_dtmf = self.dtmf.put_nowait
        # dialog state
        self.call_id = ""
        self.local_tag = ""
        self.remote_tag = ""
        self.local_uri = ""              # our From/To header value without tag
        self.remote_uri = ""
        self.remote_target = ""
        self.route_set: list[str] = []
        self.local_cseq = random.randint(1, 5000)
        self.invite: SipMessage | None = None
        self.invite_addr: tuple[str, int] | None = None
        self.offer: sdp.MediaDesc | None = None
        self.codec: tuple[int, str] | None = None
        self.sdp_session = random.randint(10**8, 10**9)
        self._got_provisional = False
        self._cancel_requested = False
        self._ack: bytes | None = None
        self._task: asyncio.Task | None = None
        self.on_state: Callable[[SipCall], None] | None = None

    # ----- media ---------------------------------------------------------
    def play(self, pcm8k: bytes) -> None:
        self.rtp.play(pcm8k)

    def flush(self) -> None:
        self.rtp.flush()

    def set_audio_handler(self, fn: Callable[[bytes], None]) -> None:
        self.rtp.on_audio = fn

    @property
    def tx_level(self) -> float:
        return self.rtp.level

    @property
    def queued_seconds(self) -> float:
        return self.rtp.queued_seconds

    # ----- control -------------------------------------------------------
    async def ring(self) -> None:
        await self.ua._ring(self)

    async def answer(self) -> None:
        await self.ua._answer(self)

    async def reject(self, code: int = 486) -> None:
        await self.ua._reject(self, code)

    async def hangup(self, reason: str = "local hangup") -> None:
        await self.ua._hangup(self, reason)

    def send_dtmf(self, digits: str) -> None:
        for d in digits:
            self.rtp.send_dtmf(d)

    def _set_state(self, state: str) -> None:
        if self.state != state:
            self.state = state
            if self.on_state:
                try:
                    self.on_state(self)
                except Exception:  # noqa: BLE001
                    log.exception("call state callback failed")

    async def _end(self, reason: str, code: int = 0) -> None:
        if self.state == "ended":
            return
        self.end_reason, self.status_code = reason, code or self.status_code
        await self.rtp.close()
        self._set_state("ended")
        self.ended.set()
        self.answered.set()  # release anyone waiting for an answer
        self.ua.calls.pop(self.call_id, None)
        log.info("sip call %s ended: %s", self.id, reason)

    def public(self) -> dict:
        return {"id": self.id, "direction": self.direction, "number": self.remote_number, "state": self.state,
                "answered_at": self.answered_at, "codec": self.codec[1] if self.codec else "",
                "end_reason": self.end_reason, "rx": self.rtp.rx_packets, "tx": self.rtp.tx_packets}


# =====================================================================
class _ClientTx:
    def __init__(self, msg: SipMessage, data: bytes, dest, reliable: bool, on_provisional):
        self.msg = msg
        self.data = data
        self.dest = dest
        self.reliable = reliable
        self.on_provisional = on_provisional
        self.future: asyncio.Future[SipMessage] = asyncio.get_running_loop().create_future()
        self.provisional = False
        self.deadline = time.monotonic() + T_TIMEOUT


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, ua: SipUserAgent):
        self.ua = ua

    def datagram_received(self, data, addr):
        self.ua._on_data(data, addr)

    def error_received(self, exc):
        log.debug("sip udp error: %s", exc)


# =====================================================================
class SipUserAgent:
    def __init__(self, settings: SipSettings,
                 on_incoming: Callable[[SipCall, SipMessage], Awaitable[None]] | None = None,
                 on_state: Callable[[dict], None] | None = None):
        self.s = settings
        self.on_incoming = on_incoming
        self.on_state = on_state
        self.contact_user = "jv" + secrets.token_hex(8)
        self.calls: dict[str, SipCall] = {}
        self.server_addr: tuple[str, int] | None = None
        self.local_addr: tuple[str, int] = ("0.0.0.0", 0)
        self.public_addr: tuple[str, int] | None = None
        self._trusted_ips: set[str] = set()
        self._udp: asyncio.DatagramTransport | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._tx: dict[tuple[str, str], _ClientTx] = {}
        self._server_tx: dict[tuple[str, str], tuple[bytes, tuple, float]] = {}
        self._auth = {"authorization": DigestState(), "proxy-authorization": DigestState()}
        self._reg_call_id = secrets.token_hex(12)
        self._reg_tag = new_tag()
        self._reg_cseq = random.randint(1, 5000)
        self._tasks: list[asyncio.Task] = []
        self._wake = asyncio.Event()
        self._running = False
        self.registration = {"state": "stopped", "reason": "", "expires_at": 0.0, "since": time.time()}

    # ----- lifecycle -------------------------------------------------------
    @property
    def reliable(self) -> bool:
        return self.s.transport in ("tcp", "tls")

    async def start(self) -> None:
        self._running = True
        self._set_reg("registering" if self.s.register else "ready", "")
        self._tasks.append(asyncio.create_task(self._supervisor()))

    async def stop(self) -> None:
        self._running = False
        for call in list(self.calls.values()):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(call.hangup("line stopped"), 3)
        if self.s.register and self.registration["state"] == "registered":
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._register(0), 3)
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()
        self._close_transport()
        self._set_reg("stopped", "")

    def _set_reg(self, state: str, reason: str, expires: float = 0.0) -> None:
        changed = (state, reason) != (self.registration["state"], self.registration["reason"])
        self.registration.update(state=state, reason=reason,
                                 expires_at=time.time() + expires if expires else 0.0)
        if changed:
            self.registration["since"] = time.time()
            log.info("sip registration: %s %s", state, reason)
        if self.on_state:
            try:
                self.on_state(self.status())
            except Exception:  # noqa: BLE001
                log.exception("sip state callback failed")

    def status(self) -> dict:
        return {**self.registration, "server": f"{self.s.server}:{self.s.port}", "transport": self.s.transport,
                "public_addr": f"{self.public_addr[0]}:{self.public_addr[1]}" if self.public_addr else "",
                "local_addr": f"{self.local_addr[0]}:{self.local_addr[1]}", "calls": [c.public() for c in self.calls.values()]}

    async def _supervisor(self) -> None:
        """Connect, register and keep the NAT binding alive; reconnect with backoff on failure."""
        backoff = 5.0
        while self._running:
            try:
                if not self._connected():
                    await self._connect()
                if self.s.register:
                    expires = await self._register(self.s.expires)
                    backoff = 5.0
                    refresh = max(20.0, min(expires * 0.5, expires - 20))
                else:
                    refresh = 3600.0
                    backoff = 5.0
                await self._keepalive_until(time.monotonic() + refresh)
            except asyncio.CancelledError:
                raise
            except (OSError, TimeoutError, SipError, ssl.SSLError) as e:
                self._set_reg("failed", str(e) or e.__class__.__name__)
                if not isinstance(e, SipError):
                    self._close_transport()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300.0)
                if self._running:
                    self._set_reg("registering", "retrying")

    async def _keepalive_until(self, until: float) -> None:
        while self._running and time.monotonic() < until:
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), min(self.s.keepalive_s, max(0.1, until - time.monotonic())))
                return  # woken early: re-register now (address change / transport loss)
            if not self._connected():
                raise OSError("signalling connection lost")
            if self.s.keepalive_s and self.server_addr:
                self._send(b"\r\n\r\n", self.server_addr)  # RFC 5626 CRLF keep-alive
            self._prune_server_tx()

    # ----- transport -------------------------------------------------------
    def _connected(self) -> bool:
        if self.reliable:
            return self._writer is not None and not self._writer.is_closing()
        return self._udp is not None

    async def _connect(self) -> None:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(self.s.server, self.s.port, family=socket.AF_INET,
                                       type=socket.SOCK_STREAM if self.reliable else socket.SOCK_DGRAM)
        if not infos:
            raise OSError(f"cannot resolve {self.s.server}")
        self.server_addr = infos[0][4][:2]
        self._trusted_ips = {i[4][0] for i in infos}
        for extra in self.s.trusted_ips:
            with contextlib.suppress(OSError):
                for i in await loop.getaddrinfo(extra, None, family=socket.AF_INET):
                    self._trusted_ips.add(i[4][0])
        if self.reliable:
            ctx = None
            if self.s.transport == "tls":
                ctx = ssl.create_default_context()
                if not self.s.tls_verify:
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.server_addr[0], self.server_addr[1], ssl=ctx,
                                        server_hostname=self.s.server if ctx else None), 15)
            self.local_addr = self._writer.get_extra_info("sockname")[:2]
            self._tasks.append(asyncio.create_task(self._stream_reader(self._reader)))
        else:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe.connect(self.server_addr)
                local_ip = probe.getsockname()[0]
            finally:
                probe.close()
            self._udp, _ = await loop.create_datagram_endpoint(lambda: _Udp(self), local_addr=("0.0.0.0", self.s.local_port))
            self.local_addr = (local_ip, self._udp.get_extra_info("sockname")[1])
        log.info("sip %s connected %s -> %s", self.s.transport, self.local_addr, self.server_addr)

    def _close_transport(self) -> None:
        if self._udp:
            self._udp.close()
            self._udp = None
        if self._writer:
            with contextlib.suppress(Exception):
                self._writer.close()
            self._writer = None

    async def _stream_reader(self, reader: asyncio.StreamReader) -> None:
        buf = b""
        try:
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                buf += chunk
                while True:
                    buf = buf.lstrip(b"\r\n")  # keep-alive pongs
                    n = frame_length(buf)
                    if n is None:
                        break
                    data, buf = buf[:n], buf[n:]
                    self._on_data(data, self.server_addr)
                if len(buf) > 256 * 1024:
                    raise OSError("oversized SIP message")
        except (OSError, ConnectionError) as e:
            log.warning("sip stream closed: %s", e)
        finally:
            self._writer = None
            self._wake.set()

    def _send(self, data: bytes, addr) -> None:
        if self.reliable:
            if self._writer and not self._writer.is_closing():
                self._writer.write(data)
        elif self._udp and addr:
            self._udp.sendto(data, addr)

    # ----- addressing ------------------------------------------------------
    @property
    def contact_host(self) -> tuple[str, int]:
        if self.s.public_ip:
            return self.s.public_ip, (self.public_addr or self.local_addr)[1]
        return self.public_addr or self.local_addr

    @property
    def media_ip(self) -> str:
        return self.s.public_ip or (self.public_addr or self.local_addr)[0]

    def _tp(self) -> str:
        return self.s.transport.upper()

    def _via(self, branch: str) -> str:
        return f"SIP/2.0/{self._tp()} {self.local_addr[0]}:{self.local_addr[1]};branch={branch};rport"

    def contact(self) -> str:
        host, port = self.contact_host
        tp = "" if self.s.transport == "udp" else f";transport={self.s.transport}"
        return f"<sip:{self.contact_user}@{host}:{port}{tp}>"

    def aor(self) -> str:
        return f"sip:{self.s.username}@{self.s.domain}"

    # ----- client transactions --------------------------------------------
    async def request(self, msg: SipMessage, dest=None, on_provisional=None, timeout: float = T_TIMEOUT) -> SipMessage:
        dest = dest or self.server_addr
        data = msg.encode()
        tx = _ClientTx(msg, data, dest, self.reliable, on_provisional)
        tx.deadline = time.monotonic() + timeout
        key = (msg.branch, msg.method)
        self._tx[key] = tx
        self._send(data, dest)
        interval = T1
        try:
            while True:
                remaining = tx.deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"{msg.method} timed out")
                wait = remaining if self.reliable or (msg.method == "INVITE" and tx.provisional) else min(interval, remaining)
                with contextlib.suppress(TimeoutError):
                    return await asyncio.wait_for(asyncio.shield(tx.future), wait)
                if not self.reliable and not (msg.method == "INVITE" and tx.provisional):
                    self._send(data, dest)
                    interval = min(interval * 2, T2) if msg.method != "INVITE" else interval * 2
                    if tx.provisional and msg.method != "INVITE":
                        interval = T2
        finally:
            self._tx.pop(key, None)

    async def _authed_request(self, build: Callable[[int], SipMessage], next_cseq: Callable[[], int], *,
                              on_provisional=None, timeout: float = T_TIMEOUT, dest=None) -> SipMessage:
        """Send, answering up to two digest challenges (401/407) with fresh CSeq/branch."""
        resp: SipMessage | None = None
        for _attempt in range(3):
            msg = build(next_cseq())
            if resp is not None and resp.status in (401, 407):
                hdr, out = ("www-authenticate", "authorization") if resp.status == 401 else \
                    ("proxy-authenticate", "proxy-authorization")
                if not self._auth[out].update(resp.get(hdr)):
                    return resp
                msg.add(out, self._auth[out].authorization(msg.method, msg.uri, self.s.auth_username, self.s.password))
            if msg.method == "INVITE":
                self._on_invite_built(msg)
            resp = await self.request(msg, dest=dest, on_provisional=on_provisional, timeout=timeout)
            if resp.status not in (401, 407):
                return resp
            if not self.s.password:
                return resp
        assert resp is not None
        return resp

    def _on_invite_built(self, msg: SipMessage) -> None:
        call = self.calls.get(msg.call_id)
        if call:
            call.invite = msg
            call._got_provisional = False

    def _base(self, method: str, uri: str, call_id: str, from_hdr: str, to_hdr: str, cseq: int,
              route: list[str] | None = None, contact: bool = True, branch: str | None = None) -> SipMessage:
        m = SipMessage(method=method, uri=uri)
        m.add("Via", self._via(branch or new_branch()))
        m.add("Max-Forwards", "70")
        for r in route or []:
            m.add("Route", r)
        m.add("From", from_hdr)
        m.add("To", to_hdr)
        m.add("Call-ID", call_id)
        m.add("CSeq", f"{cseq} {method}")
        if contact:
            m.add("Contact", self.contact())
        m.add("User-Agent", USER_AGENT)
        return m

    # ----- registration ----------------------------------------------------
    async def _register(self, expires: int) -> int:
        for _ in range(3):  # re-register at once if the trunk tells us our public address changed
            def build(cseq: int, expires: int = expires) -> SipMessage:
                m = self._base("REGISTER", f"sip:{self.s.domain}", self._reg_call_id,
                               f"<{self.aor()}>;tag={self._reg_tag}", f"<{self.aor()}>", cseq)
                m.add("Expires", str(expires))
                m.add("Allow", ALLOW)
                return m

            def nxt() -> int:
                self._reg_cseq += 1
                return self._reg_cseq

            sent_contact = self.contact()
            resp = await self._authed_request(build, nxt)
            if resp.status == 423 and resp.get("min-expires").isdigit():
                expires = int(resp.get("min-expires"))
                continue
            if not 200 <= resp.status < 300:
                hint = " (check SIP username/password)" if resp.status in (401, 403, 407) else ""
                raise SipError(f"registration rejected: {resp.status} {resp.reason}{hint}")
            if expires == 0:
                self._set_reg("unregistered", "")
                return 0
            learned = self._learn_public_address(resp)
            granted = expires
            for c in resp.get_all("contact"):
                if self.contact_user in c:
                    e = param(c, "expires")
                    if e and e.isdigit():
                        granted = int(e)
                    break
            else:
                if resp.get("expires").isdigit():
                    granted = int(resp.get("expires"))
            if learned and sent_contact != self.contact():
                log.info("public SIP address is %s:%d; re-registering with it", *self.public_addr)
                continue
            self._set_reg("registered", "", granted)
            return max(granted, 30)
        raise SipError("registration did not settle")

    def _learn_public_address(self, resp: SipMessage) -> bool:
        if self.reliable:
            return False
        via = resp.top_via
        received, rport = param(via, "received"), param(via, "rport")
        if not received and not rport:
            return False
        addr = (received or self.local_addr[0], int(rport) if rport and rport.isdigit() else self.local_addr[1])
        if addr == self.local_addr:
            changed = self.public_addr is not None
            self.public_addr = None
            return changed
        changed = addr != self.public_addr
        self.public_addr = addr
        return changed

    # ----- incoming data -----------------------------------------------------
    def _on_data(self, data: bytes, addr) -> None:
        if not data.strip():
            return
        try:
            msg = parse(data)
        except (ValueError, IndexError) as e:
            log.debug("unparseable SIP from %s: %s", addr, e)
            return
        if msg.is_request:
            asyncio.create_task(self._on_request(msg, addr))
        else:
            self._on_response(msg, addr)

    def _on_response(self, resp: SipMessage, addr) -> None:
        num, method = resp.cseq
        tx = self._tx.get((resp.branch, method))
        if tx is None:
            if method == "INVITE" and 200 <= resp.status < 300:
                call = self.calls.get(resp.call_id)
                if call and call._ack:  # retransmitted 2xx: our ACK was lost
                    self._send(call._ack, self._dest(call))
            return
        if resp.status < 200:
            tx.provisional = True
            if tx.msg.method == "INVITE":
                tx.deadline = time.monotonic() + TIMER_C
            if tx.on_provisional:
                tx.on_provisional(resp)
            return
        if tx.msg.method == "INVITE" and resp.status >= 300:
            self._send(self._ack_for_failure(tx.msg, resp), tx.dest)
        if not tx.future.done():
            tx.future.set_result(resp)

    def _ack_for_failure(self, invite: SipMessage, resp: SipMessage) -> bytes:
        ack = SipMessage(method="ACK", uri=invite.uri)
        ack.add("Via", invite.top_via)
        ack.add("Max-Forwards", "70")
        for r in invite.get_all("route"):
            ack.add("Route", r)
        ack.add("From", invite.get("from"))
        ack.add("To", resp.get("to"))
        ack.add("Call-ID", invite.call_id)
        ack.add("CSeq", f"{invite.cseq[0]} ACK")
        return ack.encode()

    # ----- server side -------------------------------------------------------
    def _respond(self, req: SipMessage, status: int, addr, *, reason: str = "", to_tag: str = "",
                 body: bytes = b"", content_type: str = "", extra: list[tuple[str, str]] | None = None,
                 cache: bool = True) -> bytes:
        r = SipMessage(status=status, reason=reason)
        vias = req.get_all("via")
        for i, v in enumerate(vias):
            if i == 0 and addr and not self.reliable:
                if ";rport" in v and param(v, "rport") == "":
                    v = v.replace(";rport", f";rport={addr[1]}", 1)
                v += f";received={addr[0]}"
            r.add("Via", v)
        if req.method == "INVITE" and 100 < status < 300:
            for rr in req.get_all("record-route"):
                r.add("Record-Route", rr)
        r.add("From", req.get("from"))
        to = req.get("to")
        if status > 100 and to_tag and "tag=" not in to:
            to += f";tag={to_tag}"
        r.add("To", to)
        r.add("Call-ID", req.call_id)
        r.add("CSeq", req.get("cseq"))
        if (req.method == "INVITE" and 100 < status < 300) or req.method == "OPTIONS":
            r.add("Contact", self.contact())
        if status in (200, 405) and req.method in ("INVITE", "OPTIONS", "UPDATE"):
            r.add("Allow", ALLOW)
        r.add("User-Agent", USER_AGENT)
        for k, v in extra or []:
            r.add(k, v)
        if body:
            r.add("Content-Type", content_type or "application/sdp")
        r.body = body
        data = r.encode()
        self._send(data, addr)
        if cache:
            self._server_tx[(req.branch, req.method)] = (data, addr, time.monotonic())
        return data

    def _prune_server_tx(self) -> None:
        cutoff = time.monotonic() - 64
        for k in [k for k, v in self._server_tx.items() if v[2] < cutoff]:
            self._server_tx.pop(k, None)

    def _trusted(self, req: SipMessage, addr) -> bool:
        if self.reliable or (addr and addr[0] in self._trusted_ips):
            return True
        user = uri_user(req.uri)
        return bool(user) and hmac.compare_digest(user.encode(), self.contact_user.encode())

    async def _on_request(self, req: SipMessage, addr) -> None:
        if req.method == "ACK":
            call = self.calls.get(req.call_id)
            if call:
                call.acked.set()
            return
        cached = self._server_tx.get((req.branch, req.method))
        if cached:  # retransmission: repeat our last response
            self._send(cached[0], cached[1] if not self.reliable else addr)
            return
        call = self.calls.get(req.call_id)
        in_dialog = call is not None and bool(req.to_tag) and req.to_tag == call.local_tag
        if not in_dialog and not self._trusted(req, addr):
            log.info("ignored SIP %s from untrusted %s", req.method, addr)
            return
        try:
            if req.method == "INVITE":
                if in_dialog:
                    await self._on_reinvite(call, req, addr)
                else:
                    await self._on_invite(req, addr)
            elif req.method == "CANCEL":
                await self._on_cancel(req, addr)
            elif req.method == "BYE":
                if call and in_dialog:
                    self._respond(req, 200, addr)
                    await call._end("remote hung up")
                else:
                    self._respond(req, 481, addr)
            elif req.method == "INFO":
                self._respond(req, 200, addr)
                if call:
                    self._info_dtmf(call, req)
            elif req.method == "UPDATE":
                await self._on_reinvite(call, req, addr) if in_dialog else self._respond(req, 481, addr)
            elif req.method in ("OPTIONS", "NOTIFY"):
                self._respond(req, 200, addr, extra=[("Accept", "application/sdp")] if req.method == "OPTIONS" else None)
            else:
                self._respond(req, 501, addr)
        except Exception:  # noqa: BLE001
            log.exception("error handling SIP %s", req.method)
            with contextlib.suppress(Exception):
                self._respond(req, 500, addr)

    def _info_dtmf(self, call: SipCall, req: SipMessage) -> None:
        ctype = req.get("content-type").lower()
        text = req.body.decode("utf-8", "replace")
        digit = ""
        if "dtmf-relay" in ctype:
            for line in text.splitlines():
                k, _, v = line.partition("=")
                if k.strip().lower() == "signal":
                    digit = v.strip()
        elif "application/dtmf" in ctype:
            digit = text.strip()
        digit = {"10": "*", "11": "#"}.get(digit, digit)
        if len(digit) == 1 and digit in "0123456789*#ABCD":
            call.dtmf.put_nowait(digit)

    async def _on_invite(self, req: SipMessage, addr) -> None:
        if req.to_tag:
            self._respond(req, 481, addr)
            return
        offer = sdp.parse(req.body.decode("utf-8", "replace")) if req.body else None
        codec = offer.codec(self.s.codecs) if offer else None
        if offer is None or codec is None or offer.port == 0:
            self._respond(req, 488, addr, to_tag=new_tag())
            return
        self._respond(req, 100, addr)
        call = SipCall(self, "inbound", caller_number(req))
        call.call_id = req.call_id
        call.remote_tag = req.from_tag
        call.local_tag = new_tag()
        call.remote_uri = _strip_tag(req.get("from"))
        call.local_uri = _strip_tag(req.get("to"))
        call.remote_target = uri_of(req.get("contact")) if req.get("contact") else uri_of(req.get("from"))
        call.route_set = req.get_all("record-route")
        call.invite, call.invite_addr, call.offer, call.codec = req, addr, offer, codec
        await call.rtp.open()
        call.rtp.set_remote(offer.ip, offer.port, codec[0], codec[1], offer.dtmf_pt)
        self.calls[call.call_id] = call
        call._set_state("incoming")
        if self.on_incoming is None:
            await self._reject(call, 480)
            return
        asyncio.create_task(self.on_incoming(call, req))

    async def _on_reinvite(self, call: SipCall, req: SipMessage, addr) -> None:
        body = b""
        if req.body:
            offer = sdp.parse(req.body.decode("utf-8", "replace"))
            codec = offer.codec(self.s.codecs) if offer else None
            if offer is None or codec is None:
                self._respond(req, 488, addr)
                return
            call.offer, call.codec = offer, codec
            call.rtp.set_remote(offer.ip, offer.port, codec[0], codec[1], offer.dtmf_pt)
            body = self._answer_sdp(call).encode()
        elif req.method == "INVITE":
            body = self._answer_sdp(call).encode()  # offer-less re-INVITE: we offer, they answer in ACK
        if req.get("contact"):
            call.remote_target = uri_of(req.get("contact"))
        self._respond(req, 200, addr, body=body)

    async def _on_cancel(self, req: SipMessage, addr) -> None:
        call = self.calls.get(req.call_id)
        if call is None or call.state != "incoming" or call.invite is None or call.invite.branch != req.branch:
            self._respond(req, 481, addr)
            return
        self._respond(req, 200, addr)
        self._respond(call.invite, 487, call.invite_addr, to_tag=call.local_tag)
        await call._end("caller hung up before answer", 487)

    def _answer_sdp(self, call: SipCall) -> str:
        assert call.codec is not None
        dtmf = call.offer.dtmf_pt if call.offer else None
        return sdp.build(self.media_ip, call.rtp.local_port, [call.codec], dtmf_pt=dtmf, session_id=call.sdp_session)

    async def _ring(self, call: SipCall) -> None:
        if call.state == "incoming" and call.invite:
            self._respond(call.invite, 180, call.invite_addr, to_tag=call.local_tag)

    async def _answer(self, call: SipCall) -> None:
        if call.state != "incoming" or call.invite is None:
            return
        data = self._respond(call.invite, 200, call.invite_addr, to_tag=call.local_tag,
                             body=self._answer_sdp(call).encode())
        call.answered_at = time.time()
        call._set_state("active")
        call.rtp.start()
        call.answered.set()
        if not self.reliable:
            asyncio.create_task(self._retransmit_2xx(call, data))

    async def _retransmit_2xx(self, call: SipCall, data: bytes) -> None:
        interval, waited = T1, 0.0
        while waited < T_TIMEOUT and call.state == "active":
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(call.acked.wait(), interval)
                return
            waited += interval
            self._send(data, call.invite_addr)
            interval = min(interval * 2, T2)
        if call.state == "active" and not call.acked.is_set():
            log.warning("no ACK for 200 OK; hanging up")
            await self._hangup(call, "no ACK from carrier")

    async def _reject(self, call: SipCall, code: int) -> None:
        if call.state == "incoming" and call.invite:
            self._respond(call.invite, code, call.invite_addr, to_tag=call.local_tag)
            await call._end(f"rejected ({code})", code)

    # ----- outbound calls -------------------------------------------------
    async def dial(self, target: str) -> SipCall:
        if not self._connected():
            raise SipError("SIP line is not connected")
        call = SipCall(self, "outbound", target)
        await call.rtp.open()
        call.call_id = secrets.token_hex(12)
        call.local_tag = new_tag()
        uri = target if target.lower().startswith(("sip:", "sips:")) else f"sip:{target}@{self.s.domain}"
        call.remote_uri = f"<{uri}>"
        call.remote_target = uri
        call.local_uri = f'"{self.s.display_name}" <sip:{self.s.from_user}@{self.s.domain}>'
        self.calls[call.call_id] = call
        call._set_state("calling")
        call._task = asyncio.create_task(self._run_outbound(call, uri))
        return call

    def _offer_sdp(self, call: SipCall) -> str:
        codecs = [(CODEC_PT[c], c) for c in self.s.codecs if c in CODEC_PT]
        return sdp.build(self.media_ip, call.rtp.local_port, codecs, session_id=call.sdp_session)

    async def _run_outbound(self, call: SipCall, uri: str) -> None:
        body = self._offer_sdp(call).encode()

        def build(cseq: int) -> SipMessage:
            m = self._base("INVITE", uri, call.call_id, f"{call.local_uri};tag={call.local_tag}", call.remote_uri, cseq)
            m.add("Allow", ALLOW)
            m.add("Content-Type", "application/sdp")
            m.body = body
            return m

        def nxt() -> int:
            call.local_cseq += 1
            return call.local_cseq

        def provisional(resp: SipMessage) -> None:
            call._got_provisional = True
            if call._cancel_requested:
                self._send_cancel(call)
                return
            if resp.status in (180, 183):
                call._set_state("ringing")
            if resp.status == 183 and resp.body:
                self._apply_answer(call, resp)
                call.rtp.start()

        try:
            resp = await self._authed_request(build, nxt, on_provisional=provisional)
        except (TimeoutError, OSError) as e:
            await call._end(f"no response from carrier ({e})", 408)
            return
        except asyncio.CancelledError:
            await call._end("cancelled")
            raise
        if 200 <= resp.status < 300:
            call.remote_tag = resp.to_tag
            call.remote_uri = resp.get("to")  # keeps their tag
            if resp.get("contact"):
                call.remote_target = uri_of(resp.get("contact"))
            call.route_set = list(reversed(resp.get_all("record-route")))
            self._send_ack(call)
            if call._cancel_requested:
                await self._send_bye(call)
                await call._end("cancelled")
                return
            if not self._apply_answer(call, resp):
                await self._send_bye(call)
                await call._end("no compatible codec", 488)
                return
            call.answered_at = time.time()
            call._set_state("active")
            call.rtp.start()
            call.answered.set()
            return
        reasons = {486: "busy", 600: "busy", 603: "declined", 480: "unavailable", 408: "no answer",
                   487: "cancelled", 404: "number not found", 484: "invalid number", 403: "forbidden by carrier",
                   401: "authentication failed", 407: "authentication failed", 402: "carrier says payment required",
                   503: "carrier unavailable"}
        await call._end(reasons.get(resp.status, f"failed: {resp.status} {resp.reason}"), resp.status)

    def _apply_answer(self, call: SipCall, resp: SipMessage) -> bool:
        md = sdp.parse(resp.body.decode("utf-8", "replace")) if resp.body else None
        codec = md.codec(self.s.codecs) if md else None
        if md is None or codec is None:
            return call.codec is not None
        call.offer, call.codec = md, codec
        call.rtp.set_remote(md.ip, md.port, codec[0], codec[1], md.dtmf_pt)
        return True

    def _dest(self, call: SipCall):
        # Trunk usage: all signalling goes through the registrar/outbound proxy (NAT-friendly, matches
        # what carriers expect). TCP/TLS reuse the single connection.
        return self.server_addr

    def _send_ack(self, call: SipCall) -> None:
        assert call.invite is not None
        ack = self._base("ACK", call.remote_target, call.call_id, f"{call.local_uri};tag={call.local_tag}",
                         call.remote_uri, call.invite.cseq[0], route=call.route_set, contact=False)
        call._ack = ack.encode()
        self._send(call._ack, self._dest(call))

    def _send_cancel(self, call: SipCall) -> None:
        inv = call.invite
        if inv is None:
            return
        c = SipMessage(method="CANCEL", uri=inv.uri)
        c.add("Via", inv.top_via)
        c.add("Max-Forwards", "70")
        for r in inv.get_all("route"):
            c.add("Route", r)
        c.add("From", inv.get("from"))
        c.add("To", inv.get("to"))
        c.add("Call-ID", inv.call_id)
        c.add("CSeq", f"{inv.cseq[0]} CANCEL")
        c.add("User-Agent", USER_AGENT)
        asyncio.create_task(self._fire_and_forget(c))

    async def _fire_and_forget(self, msg: SipMessage) -> None:
        with contextlib.suppress(Exception):
            await self.request(msg, timeout=8)

    async def _send_bye(self, call: SipCall) -> None:
        def build(cseq: int) -> SipMessage:
            if call.direction == "outbound":
                frm, to = f"{call.local_uri};tag={call.local_tag}", call.remote_uri
            else:
                frm, to = f"{call.local_uri};tag={call.local_tag}", f"{call.remote_uri};tag={call.remote_tag}"
            return self._base("BYE", call.remote_target, call.call_id, frm, to, cseq, route=call.route_set,
                              contact=False)

        def nxt() -> int:
            call.local_cseq += 1
            return call.local_cseq

        with contextlib.suppress(Exception):
            await self._authed_request(build, nxt, timeout=8, dest=self._dest(call))

    async def _hangup(self, call: SipCall, reason: str) -> None:
        if call.state == "ended":
            return
        if call.state == "incoming":
            await self._reject(call, 486 if reason == "busy" else 603)
        elif call.state in ("calling", "ringing"):
            call._cancel_requested = True
            if call._got_provisional:
                self._send_cancel(call)
            # the INVITE transaction finishes with 487 (or a 2xx we immediately BYE)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(call.ended.wait(), 10)
            if call.state != "ended":
                if call._task:
                    call._task.cancel()
                await call._end(reason)
        elif call.state == "active":
            await call.rtp.close()
            await self._send_bye(call)
            await call._end(reason)
        else:
            await call._end(reason)


def _strip_tag(value: str) -> str:
    import re

    return re.sub(r";\s*tag=[^;]*", "", value)
