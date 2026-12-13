"""Tailscale Serve control. Only `serve` (tailnet-private) is ever used — never Funnel."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

from .actions import CREATE_NO_WINDOW


def find_cli() -> str | None:
    exe = shutil.which("tailscale")
    if exe:
        return exe
    if sys.platform == "win32":
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", "")):
            p = Path(base) / "Tailscale" / "tailscale.exe"
            if base and p.exists():
                return str(p)
    return None


async def _run(*args: str, timeout: float = 15) -> tuple[int, str]:
    cli = find_cli()
    if not cli:
        return 127, "Tailscale CLI not found. Install Tailscale from https://tailscale.com/download"
    proc = await asyncio.create_subprocess_exec(cli, *args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT, creationflags=CREATE_NO_WINDOW)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        return 124, "tailscale command timed out"
    return proc.returncode or 0, out.decode("utf-8", "replace").strip()


async def status() -> dict:
    code, out = await _run("status", "--json")
    if code != 0:
        return {"installed": code != 127, "running": False, "error": out}
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return {"installed": True, "running": False, "error": "unexpected output"}
    self_node = data.get("Self") or {}
    dns = (self_node.get("DNSName") or "").rstrip(".")
    serve_code, serve_out = await _run("serve", "status", "--json")
    serving = False
    if serve_code == 0 and serve_out.strip() not in ("", "{}"):
        serving = "127.0.0.1" in serve_out or "localhost" in serve_out
    return {
        "installed": True,
        "running": data.get("BackendState") == "Running",
        "dns_name": dns,
        "url": f"https://{dns}" if dns else "",
        "serving": serving,
        "ips": self_node.get("TailscaleIPs", []),
    }


async def serve_on(port: int) -> tuple[bool, str]:
    code, out = await _run("serve", "--bg", "--https=443", f"http://127.0.0.1:{port}", timeout=30)
    return code == 0, out


async def serve_off() -> tuple[bool, str]:
    code, out = await _run("serve", "--https=443", "off")
    return code == 0, out
