"""Minimal, dependency-free SIP user agent + RTP media for pay-as-you-go SIP trunks.

Pure Python on asyncio: REGISTER (digest MD5/SHA-256), outbound/inbound INVITE,
CANCEL/BYE/OPTIONS, NAT traversal (rport, learned public address, keep-alives,
symmetric RTP), G.711 μ-law/A-law, RFC 4733 DTMF. UDP, TCP or TLS signalling.
"""
