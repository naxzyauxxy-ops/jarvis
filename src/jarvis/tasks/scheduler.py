"""Event-driven scheduler: one sleeping coroutine wakes exactly at the next due job (no polling)."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

log = logging.getLogger(__name__)

KINDS = {"daily", "interval", "once"}
ACTIONS = {"prompt", "call", "claude_code", "routine"}


def _parse_hhmm(s: str) -> tuple[int, int]:
    h, m = s.strip().split(":")[:2]
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError("time must be HH:MM")
    return h, m


def next_run(entry: dict, now: datetime) -> datetime | None:
    if not entry.get("enabled", True):
        return None
    kind = entry["kind"]
    if kind == "daily":
        h, m = _parse_hhmm(entry["at"])
        cand = now.replace(hour=h, minute=m, second=0, microsecond=0)
        days = entry.get("days")  # optional list of weekday ints, Monday=0
        for _ in range(8):
            if cand > now and (not days or cand.weekday() in days):
                return cand
            cand += timedelta(days=1)
        return None
    if kind == "interval":
        every = max(1, int(entry.get("every_min", 0) or 0))
        last = entry.get("last_run") or entry.get("created", now.timestamp())
        cand = datetime.fromtimestamp(last) + timedelta(minutes=every)
        return cand if cand > now else now + timedelta(seconds=1)
    if kind == "once":
        if entry.get("last_run"):
            return None
        at = datetime.fromisoformat(entry["at"].replace("T", " "))
        return at if at > now - timedelta(minutes=5) else None
    return None


def validate(entry: dict) -> dict:
    kind = entry.get("kind")
    action = entry.get("action")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {sorted(KINDS)}")
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {sorted(ACTIONS)}")
    if not str(entry.get("text", "")).strip():
        raise ValueError("text is required")
    if kind == "daily":
        _parse_hhmm(entry.get("at", ""))
    elif kind == "interval":
        if int(entry.get("every_min", 0) or 0) < 5:
            raise ValueError("interval must be at least 5 minutes")
    elif kind == "once":
        datetime.fromisoformat(str(entry.get("at", "")).replace("T", " "))
    return {
        "id": entry.get("id") or secrets.token_hex(3),
        "name": str(entry.get("name") or entry["text"][:30]),
        "kind": kind, "action": action, "text": str(entry["text"]),
        "at": str(entry.get("at", "")), "every_min": int(entry.get("every_min", 0) or 0),
        "days": entry.get("days"), "enabled": bool(entry.get("enabled", True)),
        "created": entry.get("created", time.time()), "last_run": entry.get("last_run"),
    }


class Scheduler:
    def __init__(self, config, bus):
        self.config = config
        self.bus = bus
        self.runner: Callable[[dict], Awaitable[None]] | None = None
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    def entries(self) -> list[dict]:
        return self.config.get("schedules", [])

    def _save(self, entries: list[dict]) -> None:
        self.config.set("schedules", entries)
        self._wake.set()
        self.bus.publish("schedules", schedules=self.snapshot())

    def add(self, entry: dict) -> dict:
        e = validate(entry)
        self._save([*self.entries(), e])
        return e

    def add_once_in(self, minutes: float, text: str, action: str = "call") -> dict:
        at = (datetime.now() + timedelta(minutes=float(minutes))).strftime("%Y-%m-%d %H:%M:%S")
        return self.add({"name": "Reminder", "kind": "once", "at": at, "action": action, "text": text})

    def remove(self, entry_id: str) -> bool:
        entries = self.entries()
        kept = [e for e in entries if e["id"] != entry_id]
        if len(kept) == len(entries):
            return False
        self._save(kept)
        return True

    def next_run_str(self, entry: dict) -> str:
        nr = next_run(entry, datetime.now())
        return nr.strftime("%a %d %b %H:%M") if nr else "never"

    def snapshot(self) -> list[dict]:
        return [{**e, "next": self.next_run_str(e)} for e in self.entries()]

    def describe(self) -> str:
        es = self.snapshot()
        return "\n".join(f"{e['id']}: {e['name']} ({e['kind']}, {e['action']}) next {e['next']}" for e in es) or "No schedules."

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        while True:
            now = datetime.now()
            due = [(next_run(e, now), e) for e in self.entries()]
            due = [(t, e) for t, e in due if t]
            if not due:
                timeout = None
            else:
                t, _ = min(due, key=lambda x: x[0])
                timeout = max(0.0, (t - now).total_seconds())
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout)
                continue  # schedules changed: recompute
            except TimeoutError:
                pass
            now = datetime.now()
            for e in self.entries():
                if e.get("last_run") and time.time() - e["last_run"] < 90:
                    continue  # already fired in this window
                nr = next_run(e, now - timedelta(seconds=60))
                if nr and nr <= now:
                    await self._fire(e)

    async def _fire(self, entry: dict) -> None:
        entries = self.entries()
        for e in entries:
            if e["id"] == entry["id"]:
                e["last_run"] = time.time()
                if e["kind"] == "once":
                    e["enabled"] = False
        self.config.set("schedules", entries)
        self.bus.publish("schedule_fired", id=entry["id"], name=entry["name"])
        if self.runner:
            asyncio.create_task(self._safe_run(entry))

    async def _safe_run(self, entry: dict) -> None:
        try:
            await self.runner(entry)  # type: ignore[misc]
        except Exception:  # noqa: BLE001
            log.exception("scheduled job %s failed", entry.get("id"))
