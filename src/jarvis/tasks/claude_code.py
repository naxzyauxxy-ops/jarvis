"""Headless Claude Code runner (`claude -p --output-format stream-json`).

Guardrails: explicit workspace (cwd), explicit tool allowlist and permission
mode, a dollar budget (--max-budget-usd), a wall-clock timeout that kills the
whole process tree, and live progress streamed to the HUD.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..system.actions import CREATE_NO_WINDOW, kill_tree

HEADLESS_NOTE = (
    "You are running headlessly on behalf of the user's desktop assistant (JARVIS); nobody can answer "
    "questions mid-run. Make reasonable decisions, keep changes inside this workspace, run the project's "
    "tests where they exist, and finish with a two or three sentence plain-English summary of what you "
    "did and anything the user must do next."
)


def find_cli(configured: str = "") -> str | None:
    if configured:
        return configured if Path(configured).exists() else shutil.which(configured)
    for name in ("claude", "claude.exe", "claude.cmd"):
        p = shutil.which(name)
        if p:
            return p
    if sys.platform == "win32":
        home = Path.home()
        for cand in (home / ".local/bin/claude.exe", home / "AppData/Roaming/npm/claude.cmd"):
            if cand.exists():
                return str(cand)
    return None


def build_argv(cli: str, cfg: dict) -> list[str]:
    argv = [cli, "-p", "--output-format", "stream-json", "--verbose",
            "--permission-mode", cfg.get("permission_mode") or "acceptEdits",
            "--append-system-prompt", HEADLESS_NOTE]
    if cfg.get("model"):
        argv += ["--model", cfg["model"]]
    budget = float(cfg.get("max_budget_usd") or 0)
    if budget > 0:
        argv += ["--max-budget-usd", f"{budget:.2f}"]
    tools = [t for t in cfg.get("allowed_tools", []) if t]
    if tools:
        argv += ["--allowedTools", ",".join(tools)]
    return argv


def describe_event(ev: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """Turn one stream-json event into HUD log lines plus state updates."""
    lines: list[str] = []
    state: dict[str, Any] = {}
    t = ev.get("type")
    if t == "system" and ev.get("subtype") == "init":
        state["session_id"] = ev.get("session_id")
        lines.append(f"⚙ session {str(ev.get('session_id', ''))[:8]} · model {ev.get('model', '?')} · cwd {ev.get('cwd', '')}")
    elif t == "assistant":
        for block in (ev.get("message") or {}).get("content", []):
            if block.get("type") == "text" and block.get("text", "").strip():
                lines.append("💬 " + block["text"].strip())
            elif block.get("type") == "tool_use":
                inp = block.get("input") or {}
                detail = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("description") or ""
                lines.append(f"🔧 {block.get('name')} {str(detail)[:160]}".rstrip())
    elif t == "user":
        for block in (ev.get("message") or {}).get("content", []):
            if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
                content = block.get("content")
                text = content if isinstance(content, str) else json.dumps(content)[:200]
                lines.append(f"⚠ tool error: {text[:200]}")
    elif t == "result":
        state.update({
            "done": True,
            "is_error": bool(ev.get("is_error")) or ev.get("subtype") not in ("success", None),
            "subtype": ev.get("subtype"),
            "result": ev.get("result") or "",
            "cost": ev.get("total_cost_usd"),
            "turns": ev.get("num_turns"),
            "duration_ms": ev.get("duration_ms"),
        })
        cost = ev.get("total_cost_usd")
        lines.append(f"🏁 {ev.get('subtype')} · {ev.get('num_turns')} turns" + (f" · ${cost:.2f}" if cost else ""))
    return lines, state


async def run(prompt: str, workspace: Path, cfg: dict, api_key: str, on_line: Callable[[str], None],
              on_proc: Callable[[int], None] | None = None) -> dict[str, Any]:
    cli = find_cli(cfg.get("cli_path", ""))
    if not cli:
        raise FileNotFoundError("Claude Code CLI not found. Install it (https://code.claude.com) and run `claude` once to sign in.")
    env = dict(os.environ)
    if cfg.get("use_api_key") and api_key:
        env["ANTHROPIC_API_KEY"] = api_key
    else:
        env.pop("ANTHROPIC_API_KEY", None)  # use the CLI's own Claude login instead of billing the API key
    proc = await asyncio.create_subprocess_exec(
        *build_argv(cli, cfg), cwd=str(workspace), env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=8 * 1024 * 1024,
        creationflags=CREATE_NO_WINDOW,
    )
    if on_proc:
        on_proc(proc.pid)
    assert proc.stdin and proc.stdout and proc.stderr
    proc.stdin.write(prompt.encode("utf-8"))
    await proc.stdin.drain()
    proc.stdin.close()

    final: dict[str, Any] = {}
    stderr_tail: list[str] = []

    async def pump_stderr():
        async for raw in proc.stderr:
            stderr_tail.append(raw.decode("utf-8", "replace").rstrip())
            del stderr_tail[:-40]

    async def pump_stdout():
        async for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                on_line(line[:500])
                continue
            lines, state = describe_event(ev)
            final.update(state)
            for ln in lines:
                on_line(ln)

    timeout = max(1, int(cfg.get("timeout_min", 45))) * 60
    try:
        await asyncio.wait_for(asyncio.gather(pump_stdout(), pump_stderr(), proc.wait()), timeout)
    except TimeoutError:
        kill_tree(proc.pid)
        final.update({"done": True, "is_error": True, "result": f"Timed out after {timeout // 60} minutes."})
    except asyncio.CancelledError:
        kill_tree(proc.pid)
        raise
    if not final.get("done"):
        final.update({"done": True, "is_error": proc.returncode != 0,
                      "result": "\n".join(stderr_tail[-10:]) or f"Claude Code exited with code {proc.returncode}"})
    final["exit_code"] = proc.returncode
    return final
