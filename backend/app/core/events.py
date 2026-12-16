from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass
class SSEEvent:
    seq: int
    event: str
    data: dict[str, Any]
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class EventBus:
    """In-memory monotonic SSE event bus with ring buffer for reconnect catch-up."""

    def __init__(self, max_history: int = 300) -> None:
        self._seq = 0
        self._history: deque[SSEEvent] = deque(maxlen=max_history)
        self._subscribers: set[asyncio.Queue[SSEEvent]] = set()

    @property
    def current_seq(self) -> int:
        return self._seq

    def publish(self, event: str, data: dict[str, Any]) -> SSEEvent:
        self._seq += 1
        item = SSEEvent(seq=self._seq, event=event, data=data)
        self._history.append(item)
        dead: list[asyncio.Queue[SSEEvent]] = []
        for q in list(self._subscribers):
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)
        return item

    def get_since(self, last_seq: int) -> tuple[list[SSEEvent], bool]:
        """Return events after last_seq, plus boolean indicating if history overflowed (needs snapshot)."""
        if last_seq <= 0:
            return [], True
        if not self._history:
            return [], False
        oldest_seq = self._history[0].seq
        if last_seq < oldest_seq - 1:
            return [], True
        return [e for e in self._history if e.seq > last_seq], False

    def subscribe(self) -> asyncio.Queue[SSEEvent]:
        q: asyncio.Queue[SSEEvent] = asyncio.Queue(maxsize=200)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[SSEEvent]) -> None:
        self._subscribers.discard(q)


event_bus = EventBus()
