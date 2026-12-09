"""The KISS connection notices a link that died without a word, and reconnects."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import socket
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest

from app.services import tnc
from app.services.tnc import KissTncClient


async def eventually(check: Callable[[], bool], wait: float = 5) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + wait
    while not check():
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


class Far:
    """The far end: accepts connections and keeps them open, saying nothing."""

    def __init__(self) -> None:
        self.writers: list[asyncio.StreamWriter] = []

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.writers.append(writer)
        with contextlib.suppress(OSError):
            while await reader.read(4096):
                pass


class Seen:
    """What the station would be told, with the reason shown at the moment the link went."""

    def __init__(self) -> None:
        self.client: KissTncClient | None = None
        self.status: list[bool] = []
        self.reasons: list[str | None] = []

    async def on_status(self, up: bool) -> None:
        self.status.append(up)
        if not up and self.client is not None:
            self.reasons.append(self.client.last_error)

    async def on_frame(self, frame: bytes) -> None:
        return None


Start = Callable[[], Awaitable[tuple[KissTncClient, Seen, Far]]]


@pytest.fixture
async def start() -> AsyncIterator[Start]:
    cleanup: list[Callable[[], Awaitable[None]]] = []

    async def make() -> tuple[KissTncClient, Seen, Far]:
        far = Far()
        server = await asyncio.start_server(far.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        seen = Seen()
        client = KissTncClient("127.0.0.1", port, seen.on_frame, seen.on_status, reconnect_seconds=0.05)
        seen.client = client
        task = asyncio.create_task(client.run())

        async def stop() -> None:
            await client.stop()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            for w in far.writers:
                w.close()
            server.close()
            await server.wait_closed()

        cleanup.append(stop)
        await eventually(lambda: client.connected)
        return client, seen, far

    yield make
    for stop in cleanup:
        await stop()


async def test_the_connection_asks_whether_the_far_end_is_still_there(start: Start) -> None:
    client, _, _ = await start()
    assert client._writer is not None
    sock = client._writer.get_extra_info("socket")
    assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)  # 1 on Linux, a flag elsewhere

    def option(name: str) -> int | None:
        number = getattr(socket, name, None)
        return None if number is None else sock.getsockopt(socket.IPPROTO_TCP, number)

    idle = option("TCP_KEEPIDLE")
    if idle is None:
        idle = option("TCP_KEEPALIVE")
    assert idle == tnc.KEEPALIVE_IDLE
    assert option("TCP_KEEPINTVL") == tnc.KEEPALIVE_INTERVAL
    assert option("TCP_KEEPCNT") == tnc.KEEPALIVE_COUNT
    if hasattr(socket, "TCP_USER_TIMEOUT"):
        assert option("TCP_USER_TIMEOUT") == tnc.DEAD_AFTER * 1000
    # A dead link is found in about a minute, not the two hours a system waits by default.
    assert tnc.DEAD_AFTER <= 90


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (TimeoutError(errno.ETIMEDOUT, "Connection timed out"), "stopped answering"),
        (ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"), "was reset"),
    ],
)
async def test_a_dead_link_is_dropped_and_connected_again(
    start: Start, monkeypatch: pytest.MonkeyPatch, error: OSError, reason: str
) -> None:
    """What the system reports when its probes go unanswered, or are refused by a far end that
    has already closed its side: the client says so and connects again."""
    readers: list[asyncio.StreamReader] = []
    real = asyncio.open_connection

    async def spy(*args: object, **kwargs: object) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await real(*args, **kwargs)  # type: ignore[arg-type]
        readers.append(reader)
        return reader, writer

    monkeypatch.setattr(asyncio, "open_connection", spy)
    client, seen, far = await start()
    assert (client.connect_count, seen.status) == (1, [True])

    readers[0].set_exception(error)  # as the transport does when the system gives up on the link

    await eventually(lambda: client.connect_count == 2 and client.connected)
    assert seen.status == [True, False, True]
    assert reason in (seen.reasons[0] or "")
    assert client.last_error is None  # cleared once the link is back
    assert len(far.writers) == 2
    # The new connection is watched as well.
    assert client._writer is not None
    assert client._writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)


async def test_a_far_end_that_closes_is_still_reconnected(start: Start) -> None:
    client, seen, far = await start()
    far.writers[0].close()
    await eventually(lambda: client.connect_count == 2 and client.connected)
    assert seen.reasons == ["TNC closed the connection"]


def test_a_system_without_keepalive_does_not_stop_the_connection() -> None:
    class Refuses:
        def setsockopt(self, *args: object) -> None:
            raise OSError(errno.ENOPROTOOPT, "Protocol not available")

    class TimingsOnly:
        """Takes the main switch, refuses every timing."""

        def __init__(self) -> None:
            self.calls = 0

        def setsockopt(self, level: int, option: int, value: int) -> None:
            self.calls += 1
            if level != socket.SOL_SOCKET:
                raise OSError(errno.ENOPROTOOPT, "Protocol not available")

    assert tnc.keep_alive(None) is False
    assert tnc.keep_alive(Refuses()) is False  # type: ignore[arg-type]
    partial = TimingsOnly()
    assert tnc.keep_alive(partial) is True  # type: ignore[arg-type]
    assert partial.calls > 1
