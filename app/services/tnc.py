"""Persistent KISS-over-TCP connection with automatic reconnect."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable

from app.services import ax25, kiss

log = logging.getLogger(__name__)

FrameHandler = Callable[[bytes], Awaitable[None]]
StatusHandler = Callable[[bool], Awaitable[None]]


class TncNotConnected(RuntimeError):
    pass


class KissTncClient:
    def __init__(
        self,
        host: str,
        port: int,
        on_frame: FrameHandler,
        on_status: StatusHandler,
        *,
        kiss_port: int = 0,
        reconnect_seconds: float = 5.0,
    ) -> None:
        self.host = host
        self.port = port
        self.kiss_port = kiss_port
        self._on_frame = on_frame
        self._on_status = on_status
        self._reconnect = reconnect_seconds
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._stopping = False
        self.last_error: str | None = None
        self.connected_since: float | None = None  # time.time()
        self.connect_count = 0
        self.frames_in = 0
        self.frames_out = 0

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def run(self) -> None:
        while not self._stopping:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port), timeout=10
                )
            except (OSError, TimeoutError) as exc:
                self.last_error = f"{exc.__class__.__name__}: {exc}"
                log.debug("TNC connect to %s:%s failed: %s", self.host, self.port, exc)
                await asyncio.sleep(self._reconnect)
                continue
            log.info("Connected to KISS TNC at %s:%s", self.host, self.port)
            self._writer = writer
            self.last_error = None
            self.connected_since = time.time()
            self.connect_count += 1
            await self._safe_status(True)
            try:
                await self._read_loop(reader)
            except (OSError, asyncio.IncompleteReadError) as exc:
                self.last_error = f"{exc.__class__.__name__}: {exc}"
            finally:
                self._writer = None
                self.connected_since = None
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                await self._safe_status(False)
                log.warning("KISS TNC connection lost")
            if not self._stopping:
                await asyncio.sleep(self._reconnect)

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        decoder = kiss.KissDecoder()
        while True:
            data = await reader.read(4096)
            if not data:
                self.last_error = "TNC closed the connection"
                return
            for port, frame in decoder.feed(data):
                if port != self.kiss_port:
                    continue
                self.frames_in += 1
                try:
                    await self._on_frame(frame)
                except Exception as exc:
                    text = " ".join(str(exc).split())[:300]
                    log.error("Could not handle a received frame (%s): %s", exc.__class__.__name__, text)
                    log.debug("Traceback for the frame above", exc_info=True)

    async def _safe_status(self, up: bool) -> None:
        try:
            await self._on_status(up)
        except Exception:
            log.exception("Error in TNC status handler")

    async def send(self, frame: bytes) -> None:
        writer = self._writer
        if writer is None or writer.is_closing():
            raise TncNotConnected("not connected to TNC")
        async with self._write_lock:
            writer.write(kiss.encode(frame, self.kiss_port))
            await writer.drain()
            self.frames_out += 1

    @property
    def can_transmit(self) -> bool:
        return self.connected

    async def send_packet(self, source: str, dest: str, path: list[str], info: str) -> None:
        """Encode one APRS packet as an AX.25 UI frame and send it."""
        frame = ax25.encode_ui(
            ax25.Address.parse(source),
            ax25.Address.parse(dest),
            [ax25.Address.parse(p) for p in path],
            info.encode("utf-8"),
        )
        await self.send(frame)

    async def stop(self) -> None:
        self._stopping = True
        if self._writer is not None:
            self._writer.close()
