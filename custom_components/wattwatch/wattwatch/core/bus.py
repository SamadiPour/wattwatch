"""In-process publish/subscribe between the device runners and the sinks, alerts and web API.

Topics: reading ((device_id, dict)), status ((device_id, dict)), event ((device_id, kind, message, data)).
Adapted from packwatch's Bus (SamadiPour/packwatch, MIT).
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger(__name__)

Handler = Callable[[Any], Awaitable[None] | None]


class Bus:
    def __init__(self) -> None:
        self._handlers: dict[str, list[Handler]] = defaultdict(list)
        self._tasks: set[asyncio.Task] = set()

    def subscribe(self, topic: str, handler: Handler) -> Callable[[], None]:
        """Call handler(payload) for every publish on topic; returns a function that unsubscribes."""
        self._handlers[topic].append(handler)

        def unsubscribe() -> None:
            if handler in self._handlers.get(topic, []):
                self._handlers[topic].remove(handler)

        return unsubscribe

    def publish(self, topic: str, payload: Any) -> None:
        for h in list(self._handlers.get(topic, [])):
            try:
                r = h(payload)
                if asyncio.iscoroutine(r):
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:  # shutting down: nothing will run it
                        r.close()
                        continue
                    t = loop.create_task(self._guard(r, topic))
                    self._tasks.add(t)
                    t.add_done_callback(self._tasks.discard)
            except Exception:
                log.exception("handler for %s failed", topic)

    @staticmethod
    async def _guard(coro: Awaitable[None], topic: str) -> None:
        try:
            await coro
        except Exception:
            log.exception("async handler for %s failed", topic)
