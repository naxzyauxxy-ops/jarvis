import math
import struct

from jarvis.comms.sip import digest, g711, sdp
from jarvis.comms.sip.message import (
    caller_number,
    frame_length,
    numbers_match,
    param,
    parse,
    uri_hostport,
    uri_of,
    uri_user,
)


def _tone(n, freq=440, rate=8000, amp=8000):
    return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / rate))) for i in range(n))


def test_g711_roundtrip_both_laws():
    pcm = _tone(800)
    for law in ("pcmu", "pcma"):
        enc = g711.encode(pcm, law)
        assert len(enc) == 800
        dec = g711.decode(enc, law)
        a = struct.unpack("<800h", pcm)
        b = struct.unpack("<800h", dec)
        assert max(abs(x - y) for x, y in zip(a, b, strict=True)) < 300  # companding error stays small
    assert g711.decode(g711.silence("pcmu", 4), "pcmu") == b"\x00\x00" * 4
    assert set(g711.decode(g711.silence("pcma", 4), "pcma")) <= {0, 8, 255, 0xF8}  # ±8: A-law has no exact zero


def test_known_ulaw_values():
    assert g711.encode(struct.pack("<h", 0), "pcmu") == b"\xff"
    assert g711.encode(struct.pack("<h", -32768), "pcmu") == b"\x00"
    assert g711.encode(struct.pack("<h", 32767), "pcmu") == b"\x80"


def test_resampling_lengths_and_lowpass():
    pcm24 = _tone(2400, freq=440, rate=24000)
    assert len(g711.down_24k_to_8k(pcm24)) == 800 * 2
    assert len(g711.up_8k_to_16k(b"\x01\x00" * 160)) == 320 * 2
    assert len(g711.up_8k_to_24k(b"\x01\x00" * 160)) == 480 * 2
    # a 10 kHz tone (above the 4 kHz Nyquist of the phone line) is strongly attenuated, not aliased
    hi = _tone(2400, freq=10000, rate=24000)
    out = struct.unpack("<800h", g711.down_24k_to_8k(hi))
    assert max(abs(x) for x in out) < 2500


def test_sip_parse_compact_and_folded():
    raw = (b"INVITE sip:jv123@10.0.0.2:5060 SIP/2.0\r\n"
           b"v: SIP/2.0/UDP 1.2.3.4;branch=z9hG4bKabc;rport\r\n"
           b"f: \"Me\" <sip:+15551234567@carrier.net>;tag=aa\r\n"
           b"t: <sip:jarvis@carrier.net>\r\n"
           b"i: call-1\r\n"
           b"CSeq: 7 INVITE\r\n"
           b"Record-Route: <sip:p1;lr>, <sip:p2;lr>\r\n"
           b"P-Asserted-Identity: <tel:+15551234567>\r\n"
           b"Subject: hello\r\n world\r\n"
           b"l: 4\r\n\r\nabcdEXTRA")
    m = parse(raw)
    assert m.method == "INVITE" and m.call_id == "call-1" and m.cseq == (7, "INVITE")
    assert m.branch == "z9hG4bKabc" and m.from_tag == "aa" and m.to_tag == ""
    assert m.get_all("record-route") == ["<sip:p1;lr>", "<sip:p2;lr>"]
    assert m.get("subject") == "hello world"
    assert m.body == b"abcd"
    assert caller_number(m) == "+15551234567"
    assert frame_length(raw[:-5]) == len(raw) - 5
    assert frame_length(raw[:40]) is None
    enc = parse(m.encode())
    assert enc.call_id == "call-1" and enc.body == b"abcd"


def test_uri_helpers_and_numbers():
    assert uri_of('"A" <sip:bob@x.com;transport=tcp>;tag=1') == "sip:bob@x.com;transport=tcp"
    assert uri_user("sip:bob@x.com") == "bob"
    assert uri_hostport("sip:bob@x.com:5080;lr") == ("x.com", 5080)
    assert param('<sip:a;lr>;expires=60', "expires") == "60"
    assert param('<sip:a;expires=1>', "expires") is None
    assert numbers_match("+1 (555) 123-4567", "15551234567")
    assert numbers_match("0044 7700 900123", "+447700900123")
    assert not numbers_match("+15551234567", "+15551234568")
    assert not numbers_match("4567", "+15551234567")


def test_sdp_negotiation():
    offer = ("v=0\r\no=- 1 1 IN IP4 203.0.113.5\r\ns=-\r\nc=IN IP4 203.0.113.5\r\nt=0 0\r\n"
             "m=audio 40000 RTP/AVP 8 0 101\r\na=rtpmap:101 telephone-event/8000\r\na=sendrecv\r\n")
    md = sdp.parse(offer)
    assert (md.ip, md.port, md.dtmf_pt) == ("203.0.113.5", 40000, 101)
    assert md.codec(["pcmu", "pcma"]) == (8, "pcma")  # the offerer's order wins
    assert md.codec(["opus"]) is None
    body = sdp.build("198.51.100.1", 12000, [(0, "pcmu")], dtmf_pt=101)
    back = sdp.parse(body)
    assert back.port == 12000 and back.codec(["pcmu"]) == (0, "pcmu") and back.dtmf_pt == 101


def test_digest_response_matches_rfc_formula():
    import hashlib

    st = digest.DigestState()
    assert st.update('Digest realm="sip.example", nonce="abc", qop="auth", algorithm=MD5, opaque="op"')
    hdr = st.authorization("REGISTER", "sip:sip.example", "alice", "pw")
    fields = dict(x.strip().split("=", 1) for x in hdr[7:].split(","))
    fields = {k: v.strip('"') for k, v in fields.items()}

    def md5(s):
        return hashlib.md5(s.encode()).hexdigest()

    ha1, ha2 = md5("alice:sip.example:pw"), md5("REGISTER:sip:sip.example")
    expect = md5(f"{ha1}:abc:{fields['nc']}:{fields['cnonce']}:auth:{ha2}")
    assert fields["response"] == expect and fields["nc"] == "00000001" and fields["opaque"] == "op"
    st.authorization("REGISTER", "sip:sip.example", "alice", "pw")
    assert st.nc == 2  # nonce count increments on reuse
    assert not digest.DigestState().update("Basic realm=x")
