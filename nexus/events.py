"""Async event bus connecting the agent engine, database, CLI, and Web UI."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from nexus.models import AgentEvent

EventCallback = Callable[[AgentEvent], Any]


class EventBus:
    """In-process pub/sub bus supporting both async queues and sync/async listeners."""

    def __init__(self) -> None:
        self._listeners: list[EventCallback] = []
        self._queues: set[asyncio.Queue[AgentEvent]] = set()

    def subscribe_callback(self, callback: EventCallback) -> None:
        """Register a listener callback called for every emitted event."""
        self._listeners.append(callback)

    def subscribe_queue(self, maxsize: int = 500) -> asyncio.Queue[AgentEvent]:
        """Create a bounded async queue for streaming consumers (e.g., SSE clients)."""
        q: asyncio.Queue[AgentEvent] = asyncio.Queue(maxsize=maxsize)
        self._queues.add(q)
        return q

    def unsubscribe_queue(self, q: asyncio.Queue[AgentEvent]) -> None:
        """Remove a streaming consumer queue."""
        self._queues.discard(q)

    async def publish(self, event: AgentEvent) -> None:
        """Emit an event to all callbacks and active stream queues."""
        for cb in list(self._listeners):
            res = cb(event)
            if isinstance(res, Awaitable):
                await res

        for q in list(self._queues):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass
