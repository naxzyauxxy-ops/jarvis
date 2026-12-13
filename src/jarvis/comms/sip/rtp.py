"""RTP media for one call: G.711 at 8 kHz, 20 ms packets, RFC 4733 DTMF, symmetric RTP.

Exists only while a call is up. Sending is paced by the event loop clock; when
Jarvis isn't speaking it sends G.711 silence so NAT pinholes stay open and the
trunk's RTP-inactivity timer never fires.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import random
import socket
import struct
import time
from collections.abc import Callable

from . import g711

log = logging.getLogger(__name__)

PTIME = 0.02
SAMPLES = 160          # 20 ms @ 8 kHz
FRAME_BYTES = SAMPLES * 2
DTMF_EVENTS = "0123456789*#ABCD"


def _is_private(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
        return a.is_private or a.is_loopback or a.is_link_local
    except ValueError:
        return False


def parse_rtp(data: bytes) -> tuple[int, bool, int, int, int, bytes] | None:
    """-> (payload_type, marker, seq, timestamp, ssrc, payload) or None."""
    if len(data) < 12 or data[0] >> 6 != 2:
        return None
    b0, b1 = data[0], data[1]
    cc = b0 & 0x0F
    pt, marker = b1 & 0x7F, bool(b1 & 0x80)
    seq, ts, ssrc = struct.unpack_from("!HII", data, 2)
    off = 12 + 4 * cc
    if b0 & 0x10:  # header extension
        if len(data) < off + 4:
            return None
        ext_len = struct.unpack_from("!H", data, off + 2)[0]
        off += 4 + 4 * ext_len
    end = len(data)
    if b0 & 0x20 and end > off:  # padding
        end -= data[-1]
    if off > end:
        return None
    return pt, marker, seq, ts, ssrc, data[off:end]


class _Proto(asyncio.DatagramProtocol):
    def __init__(self, owner: RtpSession):
        self.owner = owner

    def datagram_received(self, data, addr):
        self.owner._on_packet(data, addr)

    def error_received(self, exc):  # ICMP unreachable etc. — harmless for RTP
        log.debug("rtp socket error: %s", exc)


class RtpSession:
    def __init__(self, port_min: int = 10000, port_max: int = 20000, bind_ip: str = "0.0.0.0"):
        self.port_min, self.port_max, self.bind_ip = port_min, port_max, bind_ip
        self.transport: asyncio.DatagramTransport | None = None
        self.local_port = 0
        self.remote: tuple[str, int] | None = None
        self._sdp_ip = ""
        self.law = "pcmu"
        self.pt = 0
        self.dtmf_pt: int | None = 101
        self.on_audio: Callable[[bytes], None] | None = None   # decoded 8 kHz int16 PCM
        self.on_dtmf: Callable[[str], None] | None = None
        self._out = bytearray()
        self._sender: asyncio.Task | None = None
        self._seq = random.randint(0, 0xFFFF)
        self._ts = random.randint(0, 0xFFFFFFFF)
        self._ssrc = random.randint(0, 0xFFFFFFFF)
        self._last_seq: int | None = None
        self._last_dtmf_ts: int | None = None
        self._was_silent = True
        self.latched = False
        self.last_rx = time.monotonic()
        self.rx_packets = 0
        self.tx_packets = 0
        self.level = 0.0
        self.closed = False

    async def open(self) -> int:
        loop = asyncio.get_running_loop()
        ports = list(range(self.port_min - self.port_min % 2, self.port_max, 2))
        random.shuffle(ports)
        last_err: Exception | None = None
        for port in ports[:50]:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.bind((self.bind_ip, port))
                sock.setblocking(False)
            except OSError as e:
                last_err = e
                sock.close()
                continue
            self.transport, _ = await loop.create_datagram_endpoint(lambda: _Proto(self), sock=sock)
            self.local_port = port
            return port
        raise OSError(f"no free RTP port in {self.port_min}-{self.port_max}: {last_err}")

    def set_remote(self, ip: str, port: int, pt: int, law: str, dtmf_pt: int | None) -> None:
        self._sdp_ip = ip
        if not self.latched or (self.remote and self.remote[0] != ip and not _is_private(ip)):
            self.remote = (ip, port) if ip and port and ip != "0.0.0.0" else None
            self.latched = False
        self.pt, self.law, self.dtmf_pt = pt, law, dtmf_pt

    def start(self) -> None:
        if self._sender is None:
            self._sender = asyncio.create_task(self._send_loop())

    # ----- receive -----------------------------------------------------
    def _on_packet(self, data: bytes, addr: tuple[str, int]) -> None:
        if self.closed:
            return
        # Accept media from the signalled address; latch (symmetric RTP) when the far end is behind NAT
        # or on the signalled IP with a different port. Never let a random host hijack a public stream.
        if self.remote is None or addr != self.remote:
            if self.remote is None or addr[0] == self.remote[0] or _is_private(self._sdp_ip) or not self._sdp_ip:
                if not self.latched:
                    log.debug("rtp latched to %s (signalled %s)", addr, self.remote)
                    self.remote, self.latched = addr, True
                elif addr[0] != self.remote[0]:
                    return
                else:
                    self.remote = addr
            else:
                return
        pkt = parse_rtp(data)
        if pkt is None:
            return
        pt, _marker, seq, ts, _ssrc, payload = pkt
        self.last_rx = time.monotonic()
        self.rx_packets += 1
        if self.dtmf_pt is not None and pt == self.dtmf_pt:
            self._on_dtmf(ts, payload)
            return
        if pt == 13:  # comfort noise: the far end is silent
            if self.on_audio:
                self.on_audio(b"\x00" * FRAME_BYTES)
            return
        if pt not in (0, 8) or not payload:
            return
        if self._last_seq is not None:
            delta = (seq - self._last_seq) & 0xFFFF
            if delta == 0 or delta > 0x8000:
                return  # duplicate or late (reordered) packet
        self._last_seq = seq
        pcm = g711.decode(payload, "pcmu" if pt == 0 else "pcma")
        if self.on_audio:
            try:
                self.on_audio(pcm)
            except Exception:  # noqa: BLE001
                log.exception("rtp audio callback failed")

    def _on_dtmf(self, ts: int, payload: bytes) -> None:
        if len(payload) < 4:
            return
        event, flags = payload[0], payload[1]
        if not flags & 0x80 or ts == self._last_dtmf_ts:  # act once, on the (repeated) end packet
            return
        self._last_dtmf_ts = ts
        if event < len(DTMF_EVENTS) and self.on_dtmf:
            self.on_dtmf(DTMF_EVENTS[event])

    # ----- send --------------------------------------------------------
    def play(self, pcm8k: bytes) -> None:
        self._out.extend(pcm8k)

    def flush(self) -> None:
        self._out.clear()

    @property
    def queued_seconds(self) -> float:
        return len(self._out) / 16000.0

    def _packet(self, payload: bytes, pt: int, marker: bool = False, ts: int | None = None) -> bytes:
        hdr = struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | pt, self._seq, self._ts if ts is None else ts,
                          self._ssrc)
        self._seq = (self._seq + 1) & 0xFFFF
        return hdr + payload

    async def _send_loop(self) -> None:
        loop = asyncio.get_running_loop()
        nxt = loop.time()
        while not self.closed:
            if self.remote and self.transport:
                if len(self._out) >= FRAME_BYTES:
                    frame = bytes(self._out[:FRAME_BYTES])
                    del self._out[:FRAME_BYTES]
                    payload = g711.encode(frame, self.law)
                    marker = self._was_silent
                    self._was_silent = False
                    self.level = min(1.0, max(abs(s) for s in memoryview(frame).cast("h")) / 20000.0)
                else:
                    if self._out:  # pad the tail of a phrase
                        frame = bytes(self._out) + b"\x00" * (FRAME_BYTES - len(self._out))
                        self._out.clear()
                        payload = g711.encode(frame, self.law)
                    else:
                        payload = g711.silence(self.law, SAMPLES)
                        self._was_silent = True
                        self.level = 0.0
                    marker = False
                try:
                    self.transport.sendto(self._packet(payload, self.pt, marker), self.remote)
                    self.tx_packets += 1
                except OSError:
                    pass
            self._ts = (self._ts + SAMPLES) & 0xFFFFFFFF
            nxt += PTIME
            delay = nxt - loop.time()
            if delay < -0.2:   # event loop stalled: resynchronise instead of bursting
                nxt = loop.time()
                delay = 0
            await asyncio.sleep(max(0.0, delay))

    def send_dtmf(self, digit: str) -> None:
        """RFC 4733 digit (e.g. to drive an IVR): 3 start packets, 3 end packets, ~100 ms."""
        if self.dtmf_pt is None or not self.remote or not self.transport or digit.upper() not in DTMF_EVENTS:
            return
        ev = DTMF_EVENTS.index(digit.upper())
        ts = self._ts
        for i, dur in enumerate((160, 320, 480, 800, 800, 800)):
            end = 0x80 if i >= 3 else 0
            self.transport.sendto(self._packet(struct.pack("!BBH", ev, end | 10, dur), self.dtmf_pt, i == 0, ts),
                                  self.remote)

    async def close(self) -> None:
        self.closed = True
        if self._sender:
            self._sender.cancel()
        if self.transport:
            self.transport.close()
        self._out.clear()

