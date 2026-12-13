"""Tools Jarvis can call. Every call is schema-checked, permission-checked, audited."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import audit
from ..security.permissions import (
    ActionContext,
    PermissionDenied,
    Tier,
    default_roots,
    path_tier,
    resolve_path,
)
from ..system import actions

log = logging.getLogger(__name__)
MAX_RESULT = 20_000


@dataclass
class ToolResult:
    text: str
    error: bool = False


@dataclass
class Tool:
    name: str
    description: str
    properties: dict[str, Any]
    required: list[str]
    handler: Callable[[dict, ActionContext], Awaitable[str]]
    tier: Callable[[dict], Tier]
    summary: Callable[[dict], str]

    def definition(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "eager_input_streaming": True,
            "input_schema": {"type": "object", "properties": self.properties, "required": self.required,
                             "additionalProperties": False},
        }


_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}


def validate(tool: Tool, args: Any) -> str | None:
    if not isinstance(args, dict):
        return "input must be an object"
    for r in tool.required:
        if r not in args:
            return f"missing required field '{r}'"
    for k, v in args.items():
        spec = tool.properties.get(k)
        if spec is None:
            return f"unexpected field '{k}'"
        py = _TYPES.get(spec.get("type", "string"))
        if py and not isinstance(v, py) or (spec.get("type") == "integer" and isinstance(v, bool)):
            return f"field '{k}' must be {spec.get('type')}"
        if "enum" in spec and v not in spec["enum"]:
            return f"field '{k}' must be one of {spec['enum']}"
    return None


def S(desc: str, **kw) -> dict:
    return {"type": "string", "description": desc, **kw}


class Toolbox:
    def __init__(self, app):
        self.app = app  # late-bound access to config, broker, tasks, scheduler, calls, telemetry
        self.tools: dict[str, Tool] = {}
        self._register_all()
        self._defs = [t.definition() for t in self.tools.values()]  # stable order -> cache friendly

    def definitions(self) -> list[dict]:
        return self._defs

    # ----- helpers -----------------------------------------------------
    def _roots(self) -> list[Path]:
        return default_roots(self.app.config)

    def _ptier(self, raw: str, write: bool) -> Tier:
        try:
            return path_tier(resolve_path(raw), self._roots(), write)
        except (OSError, ValueError):
            return Tier.ELEVATED

    def add(self, name, description, properties, required, handler, tier, summary=None):
        self.tools[name] = Tool(name, description, properties, required, handler,
                                tier if callable(tier) else (lambda _a, t=tier: t),
                                summary or (lambda a, n=name: f"{n} {a}"))

    async def run(self, name: str, args: Any, ctx: ActionContext) -> ToolResult:
        tool = self.tools.get(name)
        if not tool:
            return ToolResult(f"Unknown tool '{name}'", True)
        problem = validate(tool, args)
        if problem:
            return ToolResult(f'{{"INVALID_INPUT": "{problem}"}}', True)
        needed = tool.tier(args)
        summary = tool.summary(args)
        self.app.bus.publish("tool_call", tool=name, summary=summary, tier=needed.label, actor=ctx.actor)
        try:
            await self.app.broker.check(ctx, needed, summary)
        except PermissionDenied as e:
            audit.record("tool_denied", ctx.actor, tool=name, summary=summary, reason=str(e), channel=ctx.channel)
            return ToolResult(f"PERMISSION DENIED: {e}", True)
        audit.record("tool_run", ctx.actor, tool=name, summary=summary, tier=needed.label, channel=ctx.channel)
        try:
            text = await asyncio.wait_for(tool.handler(args, ctx), timeout=600)
            text = text if isinstance(text, str) else str(text)
            if len(text) > MAX_RESULT:
                text = text[:MAX_RESULT] + "\n…[truncated]"
            self.app.bus.publish("tool_result", tool=name, ok=True, preview=text[:300])
            return ToolResult(text)
        except Exception as e:  # noqa: BLE001 - errors go back to the model
            log.warning("tool %s failed: %s", name, e)
            self.app.bus.publish("tool_result", tool=name, ok=False, preview=str(e)[:300])
            return ToolResult(f"Error: {e}", True)

    # ----- registry ----------------------------------------------------
    def _register_all(self) -> None:  # noqa: C901 - flat list of small tools
        app = self.app
        T = Tier

        async def system_status(a, ctx):
            s = await asyncio.to_thread(app.telemetry.sample)
            gpu = "; ".join(f"{g['name']} {g['util']}% {g['temp']}°C" for g in s["gpus"]) or "no NVIDIA GPU data"
            return (f"CPU {s['cpu']:.0f}%, RAM {s['ram_pct']:.0f}% of {s['ram_total'] / 2**30:.1f} GB, "
                    f"disk {s['disk_pct']}%, GPU: {gpu}, CPU temp: {s['cpu_temp'] or 'n/a'}, "
                    f"battery: {s['battery'] or 'n/a'}, net ↑{s['net_up'] / 1024:.0f} KB/s ↓{s['net_down'] / 1024:.0f} KB/s")

        self.add("get_system_status", "Current CPU, RAM, GPU, temperatures, disk, battery and network usage.",
                 {}, [], system_status, T.READ_ONLY, lambda a: "read system status")

        self.add("list_processes", "List the top processes by memory or CPU.",
                 {"sort": S("Sort key", enum=["memory", "cpu"]), "count": {"type": "integer", "description": "How many (max 40)"}},
                 [], lambda a, c: asyncio.to_thread(actions.top_processes, min(40, a.get("count", 15)), a.get("sort", "memory")),
                 T.READ_ONLY, lambda a: "list processes")

        self.add("list_directory", "List files in a folder. Paths may use ~ and environment variables.",
                 {"path": S("Folder path")}, ["path"],
                 lambda a, c: asyncio.to_thread(actions.list_dir, resolve_path(a["path"])),
                 lambda a: self._ptier(a["path"], False), lambda a: f"list {a['path']}")

        self.add("read_text_file", "Read a text file (first 200 KB).",
                 {"path": S("File path")}, ["path"],
                 lambda a, c: asyncio.to_thread(actions.read_text, resolve_path(a["path"])),
                 lambda a: self._ptier(a["path"], False), lambda a: f"read {a['path']}")

        self.add("write_text_file", "Create, overwrite or append to a text file.",
                 {"path": S("File path"), "content": S("Text to write"),
                  "append": {"type": "boolean", "description": "Append instead of overwrite"}},
                 ["path", "content"],
                 lambda a, c: asyncio.to_thread(actions.write_text, resolve_path(a["path"]), a["content"], a.get("append", False)),
                 lambda a: self._ptier(a["path"], True),
                 lambda a: f"{'append to' if a.get('append') else 'write'} {a['path']} ({len(a['content'])} chars)")

        self.add("make_directory", "Create a folder (and parents).", {"path": S("Folder path")}, ["path"],
                 lambda a, c: asyncio.to_thread(lambda: (resolve_path(a["path"]).mkdir(parents=True, exist_ok=True),
                                                         f"Created {resolve_path(a['path'])}")[1]),
                 lambda a: self._ptier(a["path"], True), lambda a: f"mkdir {a['path']}")

        def two_path_tier(a):
            return max(self._ptier(a["source"], True), self._ptier(a["destination"], True))

        self.add("move_path", "Move or rename a file or folder.",
                 {"source": S("Source path"), "destination": S("Destination path")}, ["source", "destination"],
                 lambda a, c: asyncio.to_thread(actions.move, resolve_path(a["source"]), resolve_path(a["destination"])),
                 two_path_tier, lambda a: f"move {a['source']} → {a['destination']}")

        self.add("copy_path", "Copy a file or folder.",
                 {"source": S("Source path"), "destination": S("Destination path")}, ["source", "destination"],
                 lambda a, c: asyncio.to_thread(actions.copy, resolve_path(a["source"]), resolve_path(a["destination"])),
                 lambda a: max(self._ptier(a["source"], False), self._ptier(a["destination"], True)),
                 lambda a: f"copy {a['source']} → {a['destination']}")

        self.add("delete_path", "Delete a file or folder (sent to the Recycle Bin). Always needs user approval.",
                 {"path": S("Path to delete")}, ["path"],
                 lambda a, c: asyncio.to_thread(actions.delete_to_recycle_bin, resolve_path(a["path"])),
                 T.ELEVATED, lambda a: f"DELETE {a['path']} (to Recycle Bin)")

        async def launch_app(a, ctx):
            name = a["app"].strip()
            aliases = {k.lower(): v for k, v in app.config.get("apps", {}).items()}
            if name.lower() in aliases:
                return await asyncio.to_thread(actions.launch, aliases[name.lower()], a.get("args"))
            if Path(name).suffix:
                return await asyncio.to_thread(actions.launch, resolve_path(name), a.get("args"))
            lnk = await asyncio.to_thread(actions.find_start_menu_app, name)
            if lnk:
                return await asyncio.to_thread(actions.launch, lnk)
            return f"I couldn't find an app called '{name}'. Add it under Settings → Apps."

        def launch_tier(a):
            n = a["app"].strip()
            if n.lower() in {k.lower() for k in app.config.get("apps", {})} or not Path(n).suffix:
                return T.STANDARD if not a.get("args") else T.ELEVATED
            return T.ELEVATED  # arbitrary executable path

        self.add("launch_app", "Open an application by name (Start Menu / configured alias) or path.",
                 {"app": S("App name, alias or full path"), "args": {"type": "array", "items": {"type": "string"},
                                                                     "description": "Optional arguments"}},
                 ["app"], launch_app, launch_tier, lambda a: f"launch {a['app']} {' '.join(a.get('args') or [])}".strip())

        self.add("open_url", "Open an http(s) URL in the default browser.", {"url": S("URL")}, ["url"],
                 lambda a, c: asyncio.to_thread(actions.open_url, a["url"]), T.STANDARD, lambda a: f"open {a['url']}")

        self.add("kill_process", "Terminate a process by PID or executable name. Needs approval.",
                 {"target": S("PID or process name")}, ["target"],
                 lambda a, c: asyncio.to_thread(actions.kill_process, a["target"]), T.ELEVATED,
                 lambda a: f"terminate process {a['target']}")

        self.add("run_shell", "Run a PowerShell (default) or cmd command and return its output. Needs approval.",
                 {"command": S("Command line"), "shell": S("Shell", enum=["powershell", "cmd"]),
                  "timeout_s": {"type": "integer", "description": "Timeout in seconds (max 600)"}},
                 ["command"],
                 lambda a, c: actions.run_shell(a["command"], a.get("shell", "powershell"), min(600, a.get("timeout_s", 120))),
                 T.ELEVATED, lambda a: f"run {a.get('shell', 'powershell')}: {a['command']}")

        async def run_routine(a, ctx):
            routines = app.config.get("routines", {})
            cmd = routines.get(a["name"])
            if not cmd:
                return f"No routine named '{a['name']}'. Available: {', '.join(routines) or 'none'}"
            return await actions.run_shell(cmd, "powershell", 600)

        self.add("run_routine", "Run one of the user's pre-authorised named routines (see list_routines).",
                 {"name": S("Routine name")}, ["name"], run_routine, T.STANDARD, lambda a: f"routine {a['name']}")

        self.add("list_routines", "List pre-authorised routines and app aliases.", {}, [],
                 lambda a, c: _async(f"Routines: {', '.join(app.config.get('routines', {})) or 'none'}. "
                                     f"App aliases: {', '.join(app.config.get('apps', {})) or 'none'}."),
                 T.READ_ONLY, lambda a: "list routines")

        async def start_cc(a, ctx):
            task = await app.tasks.submit_claude_code(a["task"], a.get("workspace") or None, ctx.actor,
                                                      title=a.get("title"))
            return (f"Claude Code task {task.id} started in {task.workspace}. "
                    f"The user will be called when it finishes.")

        self.add("start_claude_code",
                 "Delegate a coding / repository / engineering task to Claude Code running headlessly in the "
                 "configured workspace. Returns immediately; the user is called on completion.",
                 {"task": S("Complete, self-contained instructions for Claude Code"),
                  "title": S("Short title (max 6 words)"),
                  "workspace": S("Optional subfolder or path inside the configured workspace")},
                 ["task"], start_cc, T.STANDARD, lambda a: f"Claude Code: {a.get('title') or a['task'][:80]}")

        self.add("list_tasks", "List recent background tasks and their status.", {}, [],
                 lambda a, c: _async(app.tasks.describe()), T.READ_ONLY, lambda a: "list tasks")

        async def task_detail(a, ctx):
            t = app.tasks.get(a["task_id"])
            if not t:
                return "No such task."
            tail = "\n".join(list(t.log)[-25:])
            return f"{t.title} — {t.status}\nResult: {t.result or '(none yet)'}\nRecent log:\n{tail}"

        self.add("get_task_detail", "Status, result and recent log of a background task.",
                 {"task_id": S("Task id")}, ["task_id"], task_detail, T.READ_ONLY, lambda a: f"task {a['task_id']}")

        self.add("cancel_task", "Cancel a running background task.", {"task_id": S("Task id")}, ["task_id"],
                 lambda a, c: _async("Cancelled." if app.tasks.cancel(a["task_id"]) else "Task not running."),
                 T.STANDARD, lambda a: f"cancel task {a['task_id']}")

        async def reminder(a, ctx):
            entry = app.scheduler.add_once_in(a["minutes"], a["message"], action="call")
            return f"Reminder set for {entry['at']}; I'll call the user then."

        self.add("set_reminder", "Call the user after N minutes with a spoken message.",
                 {"minutes": {"type": "number", "description": "Minutes from now"}, "message": S("What to say")},
                 ["minutes", "message"], reminder, T.STANDARD, lambda a: f"reminder in {a['minutes']} min")

        async def schedule(a, ctx):
            entry = app.scheduler.add({
                "name": a["name"], "kind": a["kind"], "at": a.get("at", ""), "every_min": a.get("every_min", 0),
                "action": a["action"], "text": a["text"],
            })
            return f"Scheduled '{entry['name']}' (id {entry['id']}), next run {app.scheduler.next_run_str(entry)}."

        self.add("schedule_routine",
                 "Create a recurring or one-off scheduled job. kind=daily uses at='HH:MM'; kind=interval uses every_min; "
                 "kind=once uses at='YYYY-MM-DD HH:MM'. action=prompt runs `text` as a request to you unattended "
                 "and calls the user with the briefing; action=call just calls with `text`; action=claude_code starts a "
                 "Claude Code task; action=routine runs the named pre-authorised routine.",
                 {"name": S("Name"), "kind": S("Kind", enum=["daily", "interval", "once"]), "at": S("Time"),
                  "every_min": {"type": "integer", "description": "Interval minutes"},
                  "action": S("Action", enum=["prompt", "call", "claude_code", "routine"]), "text": S("Prompt / message / task / routine name")},
                 ["name", "kind", "action", "text"], schedule, T.STANDARD, lambda a: f"schedule {a['name']}")

        self.add("list_schedules", "List scheduled jobs.", {}, [],
                 lambda a, c: _async(app.scheduler.describe()), T.READ_ONLY, lambda a: "list schedules")

        self.add("remove_schedule", "Delete a scheduled job by id.", {"id": S("Schedule id")}, ["id"],
                 lambda a, c: _async("Removed." if app.scheduler.remove(a["id"]) else "Not found."),
                 T.STANDARD, lambda a: f"remove schedule {a['id']}")

        async def call_me(a, ctx):
            r = await app.calls.place_call(a["reason"], reason_key="assistant", briefing=a["reason"])
            return r["message"]

        self.add("place_call", "Ring the user's phone now and brief them when they answer.",
                 {"reason": S("What the call is about (spoken on answer)")}, ["reason"], call_me, T.STANDARD,
                 lambda a: "place call")


async def _async(value: str) -> str:
    return value
