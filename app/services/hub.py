"""Fan-out of live events to connected browsers over WebSocket."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from fastapi import WebSocket


class EventHub:
    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()

    def add(self, ws: WebSocket) -> None:
        self._clients.add(ws)

    def remove(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def broadcast(self, event: str, data: Any) -> None:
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
