"""APRS-IS (the internet side of APRS) as a connection, alongside KISS TNCs.

Receives packets matching a server-side filter and, with a valid passcode,
sends this station's own packets. It never relays traffic between RF and
the internet in either direction (that is an iGate's job).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable

from app.services.tnc import TncNotConnected as NotConnected

log = logging.getLogger(__name__)

PacketHandler = Callable[[str, str, list[str], str], Awaitable[None]]
StatusHandler = Callable[[bool], Awaitable[None]]

_LINE_RE = re.compile(r"^([A-Za-z0-9-]{1,9})>([A-Za-z0-9-]{1,9})((?:,[^,:]+)*):(.*)$", re.DOTALL)
SOFTWARE = "aprs-web-client 0.1"


def parse_line(line: str) -> tuple[str, str, list[str], str] | None:
    """``SRC>DST,PATH:info`` -> (source, dest, path, info)."""
    m = _LINE_RE.match(line)
    if not m:
        return None
    return m.group(1).upper(), m.group(2).upper(), [p for p in m.group(3).split(",") if p], m.group(4)


def _one_line(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    return f"{exc.__class__.__name__}: {text[:300]}"


class AprsIsClient:
    """Same surface as ``KissTncClient`` so the station treats both alike."""

    def __init__(
        self,
        host: str,
        port: int,
        callsign: str,
        passcode: str,
        server_filter: str,
        on_packet: PacketHandler,
        on_status: StatusHandler,
        *,
        reconnect_seconds: float = 15.0,
    ) -> None:
        self.host, self.port = host, port
        self.callsign, self.passcode, self.filter = callsign, passcode, server_filter
        self._on_packet, self._on_status = on_packet, on_status
        self._reconnect = reconnect_seconds
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._stopping = False
        self.verified = False  # server accepted the passcode: we may send
        self.server: str | None = None  # name the server gave in its login response
        self.last_error: str | None = None
        self.connected_since: float | None = None
        self.connect_count = 0
        self.frames_in = 0
        self.frames_out = 0

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    @property
    def can_transmit(self) -> bool:
        return self.connected and self.verified

    async def run(self) -> None:
        while not self._stopping:
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), 15)
            except (OSError, TimeoutError) as exc:
                self.last_error = f"{exc.__class__.__name__}: {exc}"
                await asyncio.sleep(self._reconnect)
                continue
            self._writer = writer
            self.verified = False
            self.server = None
            self.last_error = None
            self.connected_since = time.time()
            self.connect_count += 1
            try:
                login = f"user {self.callsign} pass {self.passcode} vers {SOFTWARE}"
                if self.filter:
                    login += f" filter {self.filter}"
                writer.write((login + "\r\n").encode())
                await writer.drain()
                log.info("Connected to APRS-IS at %s:%s", self.host, self.port)
                await self._safe_status(True)
                await self._read_loop(reader)
            except (OSError, asyncio.IncompleteReadError, TimeoutError) as exc:
                self.last_error = f"{exc.__class__.__name__}: {exc}"
            finally:
                self._writer = None
                self.connected_since = None
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                await self._safe_status(False)
                log.warning("APRS-IS connection lost")
            if not self._stopping:
                await asyncio.sleep(self._reconnect)

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        while True:
            # Servers send a "# ..." keepalive every ~20 s; silence means a dead link.
            raw = await asyncio.wait_for(reader.readline(), timeout=90)
            if not raw:
                self.last_error = "APRS-IS closed the connection"
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                continue
            if line.startswith("#"):
                if "logresp" in line:
                    self.verified = " verified" in line and "unverified" not in line
                    m = re.search(r"\bserver\s+(\S+)", line)
                    self.server = m.group(1)[:32] if m else None
                    if not self.verified and self.passcode != "-1":
                        self.last_error = "passcode not accepted (receive only)"
                    await self._safe_status(True)
                continue
            parsed = parse_line(line)
            if parsed is None:
                continue
            self.frames_in += 1
            try:
                await self._on_packet(*parsed)
            except Exception as exc:
                # One line naming the packet; the full traceback only when debugging.
                log.error("Could not handle APRS-IS packet %r: %s", line[:160], _one_line(exc))
                log.debug("Traceback for the packet above", exc_info=True)

    async def _safe_status(self, up: bool) -> None:
        try:
            await self._on_status(up)
        except Exception:
            log.exception("Error in APRS-IS status handler")

    async def send_packet(self, source: str, dest: str, path: list[str], info: str) -> None:
        """Send one of our own packets. The RF path is replaced by TCPIP*."""
        writer = self._writer
        if writer is None or writer.is_closing():
            raise NotConnected("not connected to APRS-IS")
        if not self.verified:
            raise NotConnected("APRS-IS login is receive-only (no valid passcode)")
        line = f"{source}>{dest},TCPIP*:{info}".replace("\r", " ").replace("\n", " ")
        async with self._write_lock:
            writer.write((line + "\r\n").encode("utf-8"))
            await writer.drain()
            self.frames_out += 1

    async def stop(self) -> None:
        self._stopping = True
        if self._writer is not None:
            self._writer.close()
