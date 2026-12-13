"""SDP offer/answer for a single audio stream: PCMU/PCMA + telephone-event (RFC 4566 / 3264)."""

from __future__ import annotations

import random
from dataclasses import dataclass, field

CODECS = {0: ("pcmu", "PCMU/8000"), 8: ("pcma", "PCMA/8000")}
DTMF_PT_DEFAULT = 101


@dataclass
class MediaDesc:
    ip: str = ""
    port: int = 0
    payload_types: list[int] = field(default_factory=list)
    rtpmap: dict[int, str] = field(default_factory=dict)
    direction: str = "sendrecv"
    ptime: int = 20

    @property
    def dtmf_pt(self) -> int | None:
        for pt, enc in self.rtpmap.items():
            if enc.lower().startswith("telephone-event/8000"):
                return pt
        return None

    def codec(self, preferred: list[str]) -> tuple[int, str] | None:
        """First payload type we support, honouring the remote's order, then our preference."""
        ours = {name: pt for pt, (name, _) in CODECS.items()}
        for pt in self.payload_types:
            enc = self.rtpmap.get(pt, CODECS.get(pt, ("", ""))[1]).upper()
            for name in preferred:
                if enc.startswith(name.upper() + "/8000") or (pt == ours.get(name) and pt not in self.rtpmap):
                    return pt, name
        return None


def parse(body: str) -> MediaDesc | None:
    md = MediaDesc()
    session_ip = ""
    in_audio = False
    found = False
    for raw in body.replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if len(line) < 2 or line[1] != "=":
            continue
        k, v = line[0], line[2:]
        if k == "c":
            parts = v.split()
            if len(parts) >= 3:
                if in_audio:
                    md.ip = parts[2].split("/")[0]
                elif not found:
                    session_ip = parts[2].split("/")[0]
        elif k == "m":
            parts = v.split()
            in_audio = parts[0] == "audio" and not found
            if in_audio:
                found = True
                md.port = int(parts[1])
                md.payload_types = [int(p) for p in parts[3:] if p.isdigit()]
        elif k == "a" and in_audio:
            if v.startswith("rtpmap:"):
                pt, _, enc = v[7:].partition(" ")
                if pt.isdigit():
                    md.rtpmap[int(pt)] = enc.strip()
            elif v in ("sendrecv", "sendonly", "recvonly", "inactive"):
                md.direction = v
            elif v.startswith("ptime:") and v[6:].strip().isdigit():
                md.ptime = int(v[6:].strip())
    if not found:
        return None
    md.ip = md.ip or session_ip
    return md


def build(ip: str, port: int, codecs: list[tuple[int, str]], dtmf_pt: int | None = DTMF_PT_DEFAULT,
          session_id: int | None = None, version: int = 1, direction: str = "sendrecv") -> str:
    sid = session_id or random.randint(10**8, 10**9)
    pts = [str(pt) for pt, _ in codecs] + ([str(dtmf_pt)] if dtmf_pt is not None else [])
    lines = [
        "v=0",
        f"o=jarvis {sid} {version} IN IP4 {ip}",
        "s=J.A.R.V.I.S.",
        f"c=IN IP4 {ip}",
        "t=0 0",
        f"m=audio {port} RTP/AVP {' '.join(pts)}",
    ]
    for pt, name in codecs:
        lines.append(f"a=rtpmap:{pt} {name.upper()}/8000")
    if dtmf_pt is not None:
        lines += [f"a=rtpmap:{dtmf_pt} telephone-event/8000", f"a=fmtp:{dtmf_pt} 0-16"]
    lines += ["a=ptime:20", f"a={direction}"]
    return "\r\n".join(lines) + "\r\n"
