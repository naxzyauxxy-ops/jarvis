"""Background task queue (Claude Code sessions) with live logs and completion callbacks."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from .. import audit, paths
from ..system.actions import kill_tree
from . import claude_code

log = logging.getLogger(__name__)


@dataclass
class Task:
    id: str
    kind: str
    title: str
    prompt: str
    workspace: str
    actor: str
    status: str = "queued"  # queued | running | succeeded | failed | cancelled
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    result: str = ""
    cost: float | None = None
    log: deque = field(default_factory=lambda: deque(maxlen=400))
    pid: int | None = None
    _task: asyncio.Task | None = None

    def public(self, with_log: bool = False) -> dict:
        d = {k: getattr(self, k) for k in ("id", "kind", "title", "workspace", "actor", "status", "created",
                                           "started", "finished", "result", "cost")}
        if with_log:
            d["log"] = list(self.log)
        return d


class TaskManager:
    def __init__(self, config, bus):
        self.config = config
        self.bus = bus
        self.tasks: dict[str, Task] = {}
        self.on_finished: list[Callable[[Task], Awaitable[None]]] = []
        self._sem: asyncio.Semaphore | None = None
        self._history_path = paths.data_dir() / "tasks.json"
        self._load_history()

    def _load_history(self) -> None:
        try:
            for d in json.loads(self._history_path.read_text("utf-8"))[-30:]:
                t = Task(d["id"], d["kind"], d["title"], "", d.get("workspace", ""), d.get("actor", ""),
                         status=d["status"], created=d["created"], started=d.get("started"),
                         finished=d.get("finished"), result=d.get("result", ""), cost=d.get("cost"))
                self.tasks[t.id] = t
        except (OSError, ValueError, KeyError):
            pass

    def _save_history(self) -> None:
        done = [t.public() for t in self.tasks.values() if t.status not in ("queued", "running")][-30:]
        try:
            self._history_path.write_text(json.dumps(done), "utf-8")
        except OSError:
            pass

    def _semaphore(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(max(1, int(self.config.get("claude_code.max_concurrent", 2))))
        return self._sem

    def resolve_workspace(self, sub: str | None) -> Path:
        base = self.config.get("claude_code.workspace")
        if not base:
            raise ValueError("No Claude Code workspace configured. Set one in the setup wizard.")
        root = Path(base).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"Workspace {root} does not exist.")
        if not sub:
            return root
        cand = Path(sub).expanduser()
        cand = (cand if cand.is_absolute() else root / cand).resolve()
        try:
            cand.relative_to(root)
        except ValueError:
            raise ValueError("Claude Code may only run inside the configured workspace.") from None
        if not cand.is_dir():
            raise ValueError(f"{cand} does not exist.")
        return cand

    async def submit_claude_code(self, prompt: str, workspace: str | None, actor: str, title: str | None = None) -> Task:
        if not self.config.get("claude_code.enabled", True):
            raise ValueError("Claude Code integration is disabled in settings.")
        ws = self.resolve_workspace(workspace)
        t = Task(secrets.token_hex(3), "claude_code", (title or prompt.strip().splitlines()[0])[:60], prompt,
                 str(ws), actor)
        self.tasks[t.id] = t
        audit.record("claude_code_start", actor, task=t.id, workspace=str(ws), prompt=prompt)
        self.bus.publish("task_update", task=t.public())
        t._task = asyncio.create_task(self._run(t))
        return t

    async def _run(self, t: Task) -> None:
        def on_line(line: str) -> None:
            stamped = time.strftime("%H:%M:%S ") + line
            t.log.append(stamped)
            self.bus.publish("task_log", task_id=t.id, line=stamped)

        def on_proc(pid: int) -> None:
            t.pid = pid

        try:
            async with self._semaphore():
                t.status, t.started = "running", time.time()
                self.bus.publish("task_update", task=t.public())
                self.bus.publish("state_hint", state="claude_code")
                res = await claude_code.run(t.prompt, Path(t.workspace), self.config.get("claude_code", {}),
                                            self.config.get("anthropic_api_key", ""), on_line, on_proc)
            t.status = "failed" if res.get("is_error") else "succeeded"
            t.result = (res.get("result") or "").strip()
            t.cost = res.get("cost")
        except asyncio.CancelledError:
            t.status, t.result = "cancelled", "Cancelled."
        except Exception as e:  # noqa: BLE001
            t.status, t.result = "failed", str(e)
            on_line(f"✖ {e}")
        finally:
            t.finished = time.time()
            t.pid = None
            audit.record("claude_code_end", t.actor, task=t.id, status=t.status, cost=t.cost)
            self.bus.publish("task_update", task=t.public())
            self._save_history()
        if t.status != "cancelled":
            for cb in self.on_finished:
                try:
                    await cb(t)
                except Exception:  # noqa: BLE001
                    log.exception("task completion callback failed")

    def cancel(self, task_id: str) -> bool:
        t = self.tasks.get(task_id)
        if not t or t.status not in ("queued", "running"):
            return False
        if t.pid:
            kill_tree(t.pid)
        if t._task:
            t._task.cancel()
        return True

    def cancel_all(self) -> int:
        return sum(self.cancel(tid) for tid in list(self.tasks))

    def get(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)

    def active_count(self) -> int:
        return sum(1 for t in self.tasks.values() if t.status in ("queued", "running"))

    def snapshot(self) -> list[dict]:
        return [t.public() for t in sorted(self.tasks.values(), key=lambda x: x.created, reverse=True)[:30]]

    def describe(self) -> str:
        items = sorted(self.tasks.values(), key=lambda x: x.created, reverse=True)[:10]
        if not items:
            return "No tasks."
        return "\n".join(f"{t.id}: {t.title} — {t.status}" + (f" (${t.cost:.2f})" if t.cost else "") for t in items)
