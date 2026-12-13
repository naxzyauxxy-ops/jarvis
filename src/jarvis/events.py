"""Tiny async pub/sub used to fan events out to HUD clients, calls and logs.

Subscribers get a bounded queue; a slow client drops old events instead of
growing memory without limit.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any


class EventBus:
    def __init__(self, history: int = 200):
        self._subs: set[asyncio.Queue] = set()
        self.recent: deque[dict[str, Any]] = deque(maxlen=history)

    def publish(self, type_: str, **data: Any) -> dict[str, Any]:
        event = {"type": type_, "ts": time.time(), **data}
        if type_ not in {"telemetry", "audio_level", "task_log"}:
            self.recent.append(event)
        for q in list(self._subs):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(event)
        return event

    def subscribe(self, maxsize: int = 500) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)
