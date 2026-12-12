"""Lightweight in-process async domain event bus and SSE live-stream hub."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)

EventHandler = Callable[[Any], Awaitable[None]]


class EventBus:
    """Decouples upstream sync/alert state transitions from downstream cache/SSE side effects."""

    def __init__(self) -> None:
        self._handlers: dict[type[Any], list[EventHandler]] = defaultdict(list)
        self._sse_subscribers: dict[int | None, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)

    def subscribe(self, event_type: type[Any], handler: EventHandler) -> None:
        self._handlers[event_type].append(handler)

    async def publish(self, event: Any) -> None:
        for handler in list(self._handlers.get(type(event), ())):
            try:
                await handler(event)
            except Exception:
                logger.exception("Unhandled error in domain event handler for %s", type(event).__name__)

    def open_sse_queue(self, user_id: int) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        self._sse_subscribers[user_id].add(queue)
        return queue

    def close_sse_queue(self, user_id: int, queue: asyncio.Queue[dict[str, Any]]) -> None:
        subscribers = self._sse_subscribers.get(user_id)
        if subscribers:
            subscribers.discard(queue)
            if not subscribers:
                self._sse_subscribers.pop(user_id, None)

    def broadcast_sse(self, event_name: str, data: dict[str, Any], user_id: int | None = None) -> None:
        """Push lightweight signal event to one specific user or all connected users."""
        message = {"event": event_name, "data": data}
        target_queues: list[asyncio.Queue[dict[str, Any]]] = []
        if user_id is not None:
            target_queues.extend(self._sse_subscribers.get(user_id, ()))
        else:
            for queues in self._sse_subscribers.values():
                target_queues.extend(queues)

        for queue in target_queues:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                pass
