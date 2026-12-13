"""SIP message parsing and construction (RFC 3261), with compact header forms."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field

COMPACT = {"v": "via", "f": "from", "t": "to", "i": "call-id", "m": "contact", "l": "content-length",
           "c": "content-type", "k": "supported", "e": "content-encoding", "s": "subject", "o": "event"}
CANONICAL = {"via": "Via", "from": "From", "to": "To", "call-id": "Call-ID", "cseq": "CSeq", "contact": "Contact",
             "content-length": "Content-Length", "content-type": "Content-Type", "max-forwards": "Max-Forwards",
             "www-authenticate": "WWW-Authenticate", "proxy-authenticate": "Proxy-Authenticate",
             "authorization": "Authorization", "proxy-authorization": "Proxy-Authorization",
             "record-route": "Record-Route", "route": "Route", "user-agent": "User-Agent", "allow": "Allow",
             "expires": "Expires", "supported": "Supported", "p-asserted-identity": "P-Asserted-Identity",
             "remote-party-id": "Remote-Party-ID", "reason": "Reason"}

REASONS = {100: "Trying", 180: "Ringing", 183: "Session Progress", 200: "OK", 400: "Bad Request",
           403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 415: "Unsupported Media Type",
           480: "Temporarily Unavailable", 481: "Call/Transaction Does Not Exist", 486: "Busy Here",
           487: "Request Terminated", 488: "Not Acceptable Here", 500: "Server Internal Error",
           501: "Not Implemented", 503: "Service Unavailable", 603: "Decline"}

ALLOW = "INVITE, ACK, CANCEL, BYE, OPTIONS, INFO, UPDATE, NOTIFY"
_PARAM_RE = re.compile(r";\s*([^=;\s]+)(?:=([^;]*))?")


def new_branch() -> str:
    return "z9hG4bK" + secrets.token_hex(8)


def new_tag() -> str:
    return secrets.token_hex(6)


@dataclass
class SipMessage:
    method: str = ""                 # request method, or "" for responses
    uri: str = ""
    status: int = 0
    reason: str = ""
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""

    @property
    def is_request(self) -> bool:
        return bool(self.method)

    # ----- headers -----------------------------------------------------
    def get(self, name: str, default: str = "") -> str:
        n = name.lower()
        for k, v in self.headers:
            if k.lower() == n:
                return v
        return default

    def get_all(self, name: str) -> list[str]:
        n = name.lower()
        out: list[str] = []
        for k, v in self.headers:
            if k.lower() == n:
                out.extend(_split_commas(v) if n in ("via", "record-route", "route", "contact") else [v])
        return out

    def set(self, name: str, value: str) -> None:
        self.remove(name)
        self.headers.append((CANONICAL.get(name.lower(), name), value))

    def add(self, name: str, value: str) -> None:
        self.headers.append((CANONICAL.get(name.lower(), name), value))

    def remove(self, name: str) -> None:
        n = name.lower()
        self.headers = [(k, v) for k, v in self.headers if k.lower() != n]

    @property
    def call_id(self) -> str:
        return self.get("call-id")

    @property
    def cseq(self) -> tuple[int, str]:
        num, _, method = self.get("cseq").strip().partition(" ")
        try:
            return int(num), method.strip().upper()
        except ValueError:
            return 0, method.strip().upper()

    @property
    def top_via(self) -> str:
        vias = self.get_all("via")
        return vias[0] if vias else ""

    @property
    def branch(self) -> str:
        return param(self.top_via, "branch") or ""

    @property
    def from_tag(self) -> str:
        return param(self.get("from"), "tag") or ""

    @property
    def to_tag(self) -> str:
        return param(self.get("to"), "tag") or ""

    # ----- wire format -------------------------------------------------
    def encode(self) -> bytes:
        first = f"{self.method} {self.uri} SIP/2.0" if self.is_request else \
            f"SIP/2.0 {self.status} {self.reason or REASONS.get(self.status, 'Unknown')}"
        hdrs = [(k, v) for k, v in self.headers if k.lower() != "content-length"]
        lines = [first] + [f"{k}: {v}" for k, v in hdrs] + [f"Content-Length: {len(self.body)}", "", ""]
        return "\r\n".join(lines).encode("utf-8") + self.body

    def __str__(self) -> str:  # for logs
        return self.encode().decode("utf-8", "replace")


def _split_commas(value: str) -> list[str]:
    """Split a header list on commas that are outside <...> and quotes."""
    out, cur, depth, quoted = [], [], 0, False
    for ch in value:
        if ch == '"':
            quoted = not quoted
        elif not quoted and ch == "<":
            depth += 1
        elif not quoted and ch == ">":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0 and not quoted:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


def parse(data: bytes) -> SipMessage:
    head, sep, body = data.partition(b"\r\n\r\n")
    if not sep:
        head, sep, body = data.partition(b"\n\n")
    text = head.decode("utf-8", "replace")
    lines = text.replace("\r\n", "\n").split("\n")
    first = lines[0].strip()
    msg = SipMessage()
    if first.startswith("SIP/2.0"):
        parts = first.split(" ", 2)
        msg.status = int(parts[1])
        msg.reason = parts[2] if len(parts) > 2 else ""
    else:
        parts = first.split(" ")
        if len(parts) != 3 or not parts[2].startswith("SIP/"):
            raise ValueError("not a SIP message")
        msg.method, msg.uri = parts[0].upper(), parts[1]
    cur_name = None
    for line in lines[1:]:
        if not line:
            continue
        if line[0] in " \t" and msg.headers:  # folded continuation
            k, v = msg.headers[-1]
            msg.headers[-1] = (k, v + " " + line.strip())
            continue
        name, _, value = line.partition(":")
        name = name.strip()
        cur_name = COMPACT.get(name.lower(), name)
        msg.headers.append((CANONICAL.get(cur_name.lower(), cur_name), value.strip()))
    length = msg.get("content-length")
    if length.isdigit():
        body = body[: int(length)]
    msg.body = body
    return msg


def frame_length(buf: bytes) -> int | None:
    """For stream transports: total length of the first complete message in buf, else None."""
    end = buf.find(b"\r\n\r\n")
    if end < 0:
        return None
    head = buf[:end].decode("utf-8", "replace")
    m = re.search(r"^(?:content-length|l)\s*:\s*(\d+)", head, re.I | re.M)
    length = int(m.group(1)) if m else 0
    total = end + 4 + length
    return total if len(buf) >= total else None


# ----- header value helpers ---------------------------------------------
def param(value: str, name: str) -> str | None:
    """Parameter of a header value, ignoring parameters inside the <URI>."""
    tail = value.rsplit(">", 1)[-1] if ">" in value else value
    for m in _PARAM_RE.finditer(tail):
        if m.group(1).lower() == name.lower():
            return (m.group(2) or "").strip().strip('"')
    return None


def uri_of(value: str) -> str:
    """The URI inside a name-addr ("Name" <sip:x@y>;tag=..) or a bare addr-spec."""
    if "<" in value:
        return value[value.index("<") + 1: value.index(">")]
    return value.split(";", 1)[0].strip()


def uri_user(uri: str) -> str:
    u = uri.split(":", 1)[1] if ":" in uri else uri
    return u.split("@", 1)[0].split(";", 1)[0] if "@" in u else ""


def uri_hostport(uri: str) -> tuple[str, int | None]:
    u = uri.split(":", 1)[1] if uri.lower().startswith(("sip:", "sips:")) else uri
    u = u.split("@", 1)[-1].split(";", 1)[0].split("?", 1)[0]
    if u.startswith("["):
        host, _, rest = u[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else None
    host, _, port = u.partition(":")
    return host, int(port) if port.isdigit() else None


def caller_number(msg: SipMessage) -> str:
    """Best-effort caller ID: P-Asserted-Identity, then Remote-Party-ID, then From."""
    for h in ("p-asserted-identity", "remote-party-id", "from"):
        v = msg.get(h)
        if v:
            user = uri_user(uri_of(v))
            if user:
                return user
            if uri_of(v).lower().startswith("tel:"):
                return uri_of(v)[4:].split(";", 1)[0]
    return ""


def normalize_number(n: str) -> str:
    """Digits with an optional leading '+', for comparing caller IDs."""
    n = (n or "").strip()
    plus = n.startswith("+")
    digits = re.sub(r"\D", "", n)
    return ("+" if plus else "") + digits


def numbers_match(a: str, b: str) -> bool:
    """Compare phone numbers tolerant of +/00/national prefixes: last 9+ digits must match exactly."""
    da, db = re.sub(r"\D", "", a or ""), re.sub(r"\D", "", b or "")
    if not da or not db:
        return False
    if da == db:
        return True
    k = min(len(da), len(db))
    return k >= 9 and da[-k:] == db[-k:]
