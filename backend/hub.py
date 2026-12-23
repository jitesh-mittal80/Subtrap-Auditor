"""In-process pub/sub hub for audit execution events.

The audit runs once in a background task; it publishes real LangGraph-derived events
here. Both transports — the SSE stream (browser fetch) and the authenticated WebSocket —
subscribe to the same hub, so progress is never fabricated or duplicated-work.

Event dicts carry the transport-neutral payload: ``{"event": "thread"|"notice"|"node"|
"result"|"status"|"error", "data": {...}}``. Terminal events (``status`` / ``error``)
close the thread's subscribers.
"""
import asyncio
import logging
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

logger = logging.getLogger("subtrap.hub")

REPLAY_LIMIT = 128
TERMINAL_EVENTS = {"status", "error"}


class AuditHub:
    def __init__(self) -> None:
        self._log: dict[str, deque] = {}
        self._subs: dict[str, set[asyncio.Queue]] = {}
        self._closed: set[str] = set()

    # -- publishing ------------------------------------------------------- #

    def publish(self, thread_id: str, event: dict[str, Any]) -> None:
        """Record an event and fan it out to every live subscriber."""
        log = self._log.setdefault(thread_id, deque(maxlen=REPLAY_LIMIT))
        log.append(event)
        while len(self._log) > REPLAY_LIMIT:  # bound memory across finished threads
            oldest = next(iter(self._log))
            if oldest == thread_id:
                break
            self.drop(oldest)
        for queue in list(self._subs.get(thread_id, ())):
            try:
                queue.put_nowait(event)
            except Exception:  # noqa: BLE001 - a broken subscriber must not kill the run
                logger.debug("Dropping event for a closed subscriber on %s", thread_id)
        if event.get("event") in TERMINAL_EVENTS:
            self._closed.add(thread_id)
            self._subs.pop(thread_id, None)

    def close(self, thread_id: str) -> None:
        """Mark a finished thread; late subscribers still get the replayed events."""
        self._closed.add(thread_id)
        self._subs.pop(thread_id, None)

    def drop(self, thread_id: str) -> None:
        """Forget a thread entirely (terminal event already replayed to everyone)."""
        self._log.pop(thread_id, None)
        self._subs.pop(thread_id, None)
        self._closed.discard(thread_id)

    # -- subscribing ------------------------------------------------------ #

    def replay(self, thread_id: str) -> list[dict[str, Any]]:
        return list(self._log.get(thread_id, ()))

    def is_closed(self, thread_id: str) -> bool:
        return thread_id in self._closed

    @asynccontextmanager
    async def subscribe(self, thread_id: str) -> AsyncIterator[Optional[asyncio.Queue]]:
        """Yield a queue receiving this thread's events; replays history first.

        The returned queue is ``None`` when the thread already finished — callers then
        iterate the replay only.
        """
        queue: Optional[asyncio.Queue] = None
        if thread_id not in self._closed:
            queue = asyncio.Queue()
            self._subs.setdefault(thread_id, set()).add(queue)
        try:
            yield queue
        finally:
            if queue is not None:
                subs = self._subs.get(thread_id)
                if subs is not None:
                    subs.discard(queue)
                    if not subs:
                        self._subs.pop(thread_id, None)
