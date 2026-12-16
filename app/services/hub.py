"""Fan-out of live events to connected browsers over WebSocket, and to plugins."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any

from fastapi import WebSocket

log = logging.getLogger(__name__)


class EventHub:
    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        # Called with every event, in this process (the plugins).  They must not wait or raise.
        self.listeners: list[Callable[[str, Any], None]] = []

    def add(self, ws: WebSocket) -> None:
        self._clients.add(ws)

    def remove(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def broadcast(self, event: str, data: Any) -> None:
        for listener in self.listeners:
            try:
                listener(event, data)
            except Exception:
                log.exception("An event listener failed on %s", event)
        if not self._clients:
            return
        payload = {"type": event, "data": data}
        clients = list(self._clients)
        results = await asyncio.gather(
            *(asyncio.wait_for(c.send_json(payload), timeout=5) for c in clients),
            return_exceptions=True,
        )
        for client, result in zip(clients, results, strict=True):
            if isinstance(result, BaseException):
                self.remove(client)
                with contextlib.suppress(Exception):
                    await client.close()
