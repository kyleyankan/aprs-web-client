"""Comeback alerts: a watched callsign heard again after a long silence."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update

from app.core.config import Settings
from app.core.db import utcnow
from app.main import create_app
from app.models import Station
from app.plugins.comeback import span, too_broad
from app.services.station import AprsStation
from tests.api.test_integration import TncStub, eventually

POSITION = "!4007.40N/07525.93W-Balloon"


class IsServer:
    """An APRS-IS server that remembers every login it was sent."""

    def __init__(self) -> None:
        self.logins: list[str] = []
        self.writer: asyncio.StreamWriter | None = None

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"# aprsc test\r\n")
        login = (await reader.readline()).decode().strip()
        if not login:
            return  # the app hung up before logging in
        writer.write(f"# logresp {login.split()[1]} verified, server TEST\r\n".encode())
        await writer.drain()
        self.logins.append(login)
        self.writer = writer
        while await reader.readline():
            pass

    def filter(self) -> str:
        return self.logins[-1].split(" filter ", 1)[1] if " filter " in self.logins[-1] else ""

    async def send(self, line: str) -> None:
        assert self.writer is not None
        self.writer.write((line + "\r\n").encode())
        await self.writer.drain()


class Run:
    def __init__(self, client: httpx.AsyncClient, stub: TncStub, station: AprsStation) -> None:
        self.client, self.stub, self.station = client, stub, station

    async def alerts(self) -> list[dict[str, Any]]:
        got = (await self.client.get("/api/alerts")).json()
        return [a for a in reversed(got) if a["kind"] == "comeback"]

    async def until_alerts(self, count: int) -> list[dict[str, Any]]:
        async def enough() -> bool:
            return len(await self.alerts()) >= count

        await eventually(enough)
        return await self.alerts()

    async def status(self) -> dict[str, Any]:
        plugins = (await self.client.get("/api/plugins")).json()["plugins"]
        entry = next(p for p in plugins if p["name"] == "comeback")
        assert entry["state"] == "running" and entry["errors"] == 0, entry
        return dict(entry["status"])

    async def heard(self, name: str) -> None:
        async def known() -> bool:
            return any(s["name"] == name for s in (await self.client.get("/api/stations")).json())

        await eventually(known)
        await asyncio.sleep(0.2)  # let the plugin take its turn


Start = Callable[..., Any]


@pytest.fixture
async def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Start]:
    """start(COMEBACK_...=value) runs the app with the plugin on.  Calling it again starts the
    app afresh on the same database, as a restart would."""
    for key in ("CALLS", "WATCH_LIST", "AFTER_HOURS", "FIRST", "APRSIS"):
        monkeypatch.delenv(f"COMEBACK_{key}", raising=False)

    # One TNC address for every start: saved settings remember it across a restart.
    stubs: list[TncStub] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await stubs[-1].handle(reader, writer)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)

    @asynccontextmanager
    async def run(**env: str) -> AsyncIterator[Run]:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        stub = TncStub()
        stubs.append(stub)
        settings = Settings(
            mycall="N0TEST-5",
            tnc_host="127.0.0.1",
            tnc_port=server.sockets[0].getsockname()[1],
            tnc_reconnect_seconds=0.2,
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
            tiles_dir=str(tmp_path / "tiles"),
            tile_autocache=False,
            plugins="comeback",
            plugins_dir=str(tmp_path / "no-plugins"),
        )
        app: FastAPI = create_app(settings)
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(stub.connected.wait(), 5)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                yield Run(client, stub, app.state.station)

    yield run
    server.close()


async def test_alerts_the_first_time_and_after_a_long_silence(start: Start) -> None:
    async with start(COMEBACK_CALLS="w1aw-11, KD2ABC*  K3*") as r:
        await r.stub.send("W1AW-11", POSITION)
        first = (await r.until_alerts(1))[0]
        assert first["station"] == "W1AW-11" and first["read"] is False
        assert first["text"] == (
            "W1AW-11 heard for the first time, or the first in a long while, "
            "now at 40.123, -75.432 (heard on TNC)"
        )
        await r.stub.send("W1AW-11", POSITION.replace("Balloon", "Still here"))  # heard again: no news
        await r.stub.send("N3OTH", POSITION)  # not followed
        await r.heard("N3OTH")
        assert len(await r.alerts()) == 1
        await r.stub.send("KD2ABC-12", POSITION)  # matches KD2ABC*
        await r.stub.send("K3XYZ", POSITION)  # matches K3*, though that is too broad to ask APRS-IS for
        assert [a["station"] for a in await r.until_alerts(3)] == ["W1AW-11", "KD2ABC-12", "K3XYZ"]
        status = await r.status()
        assert status["Following"] == "W1AW-11, KD2ABC*, K3*" and status["Alerts raised"] == 3
        assert status["Alerts when silent for"] == "24 h" and "Silent now" not in status
        assert status["Asked of APRS-IS"] == "b/W1AW-11/KD2ABC* o/W1AW-11/KD2ABC*"
        assert status["Not asked of APRS-IS"] == "K3* (too broad: needs 4 characters before the *)"
        # Three days pass for one of them (as the database will tell the next start).
        async with r.station.sm() as s:
            long_ago = utcnow() - timedelta(days=3, hours=2, minutes=5)
            await s.execute(update(Station).where(Station.name == "W1AW-11").values(last_heard=long_ago))
            await s.commit()

    async with start(COMEBACK_CALLS="w1aw-11, KD2ABC*  K3*") as r:
        assert (await r.status())["Silent now"] == "W1AW-11 (3 days 2 h)"
        await r.stub.send("KD2ABC-12", POSITION)  # away only as long as the restart took
        await r.heard("KD2ABC-12")
        await r.stub.send("W1AW-11", POSITION)
        alerts = await r.until_alerts(4)
        assert len(alerts) == 4 and alerts[3]["station"] == "W1AW-11"
        assert alerts[3]["text"].startswith("W1AW-11 is back after 3 days 2 h: last heard ")
        assert alerts[3]["text"].endswith(" UTC, now at 40.123, -75.432 (heard on TNC)")
        assert "Silent now" not in await r.status()
        await r.stub.send("W1AW-11", POSITION.replace("Balloon", "And again"))
        await r.heard("W1AW-11")
        assert len(await r.alerts()) == 4


async def test_settings(start: Start) -> None:
    async with start(COMEBACK_CALLS="W1AW-11", COMEBACK_FIRST="false", COMEBACK_AFTER_HOURS="0.5") as r:
        await r.stub.send("W1AW-11", POSITION)
        await r.heard("W1AW-11")
        assert await r.alerts() == []  # the first time is not news when COMEBACK_FIRST is off
        assert (await r.status())["Alerts when silent for"] == "30 min"
        async with r.station.sm() as s:
            await s.execute(update(Station).values(last_heard=utcnow() - timedelta(minutes=45)))
            await s.commit()
    async with start(COMEBACK_CALLS="W1AW-11", COMEBACK_FIRST="false", COMEBACK_AFTER_HOURS="0.5") as r:
        await r.stub.send("W1AW-11", POSITION)
        assert (await r.until_alerts(1))[0]["text"].startswith("W1AW-11 is back after 45 min: ")
    async with start(COMEBACK_AFTER_HOURS="soon") as r:
        plugins = (await r.client.get("/api/plugins")).json()["plugins"]
        entry = next(p for p in plugins if p["name"] == "comeback")
        assert (
            entry["state"] == "failed" and entry["error"] == "COMEBACK_AFTER_HOURS must be a number of hours"
        )


async def test_follows_the_watch_list_and_widens_the_aprs_is_filter(start: Start) -> None:
    aprs_is = IsServer()
    server = await asyncio.start_server(aprs_is.handle, "127.0.0.1", 0)
    conn = {
        "id": "is1",
        "kind": "aprsis",
        "name": "APRS-IS",
        "host": "127.0.0.1",
        "port": server.sockets[0].getsockname()[1],
        "passcode": "12345",
        "filter": "",
    }

    async def logins(count: int) -> None:
        async def enough() -> bool:
            return len(aprs_is.logins) >= count

        await eventually(enough)

    async with start() as r:
        cfg = (await r.client.get("/api/config")).json()
        cfg = cfg | {"tncs": [cfg["tncs"][0], conn]}
        assert (await r.client.put("/api/config", json=cfg)).status_code == 200
        await logins(1)
        assert aprs_is.filter() == "b/N0TEST-5"  # nothing followed yet: the usual filter
        assert (await r.status())["Following"].startswith("nothing yet")

        # A balloon goes on the watch list in Settings: APRS-IS is asked for it, wherever it is.
        cfg = cfg | {"watch_calls": "n0bal-11\nk3*"}
        assert (await r.client.put("/api/config", json=cfg)).status_code == 200
        await logins(2)
        assert aprs_is.filter() == "b/N0TEST-5 b/N0BAL-11 o/N0BAL-11"
        status = (await r.client.get("/api/status")).json()
        assert status["tncs"][1]["effective_filter"] == "b/N0TEST-5 b/N0BAL-11 o/N0BAL-11"
        assert (await r.status())["Never heard"] == "N0BAL-11"

        async def connected() -> bool:
            return bool((await r.client.get("/api/status")).json()["tncs"][1]["connected"])

        await eventually(connected)
        await aprs_is.send(f"N0BAL-11>APRS,TCPIP*,qAC,T2TEST:{POSITION}")
        alert = (await r.until_alerts(1))[0]
        assert (
            alert["text"].startswith("N0BAL-11 heard for the first time")
            and "(heard on APRS-IS)" in alert["text"]
        )

    # A restart asks for it at the first login: no second connection to change the filter.
    before = len(aprs_is.logins)
    async with start() as r:
        await logins(before + 1)
        assert aprs_is.filter() == "b/N0TEST-5 b/N0BAL-11 o/N0BAL-11"
        await asyncio.sleep(0.5)
        assert len(aprs_is.logins) == before + 1
        # Off the watch list: the filter goes back to what it was.
        cfg = (await r.client.get("/api/config")).json() | {"watch_calls": ""}
        assert (await r.client.put("/api/config", json=cfg)).status_code == 200
        await logins(before + 2)
        assert aprs_is.filter() == "b/N0TEST-5"

    # With the watch list left out, or APRS-IS left alone, only the usual filter is sent.
    async with start(COMEBACK_CALLS="W1AW-11", COMEBACK_APRSIS="false") as r:
        await logins(before + 3)
        assert aprs_is.filter() == "b/N0TEST-5"
        assert "Asked of APRS-IS" not in await r.status()
    server.close()


def test_what_is_too_broad_and_how_a_silence_reads() -> None:
    assert too_broad("K3*") and too_broad("*") and too_broad("W1A*-11")
    assert not too_broad("KD2ABC*") and not too_broad("W1AW-11") and not too_broad("W1AW*")
    assert span(timedelta(minutes=45)) == "45 min" and span(timedelta(hours=30)) == "30 h"
    assert (
        span(timedelta(days=2)) == "2 days" and span(timedelta(days=12, hours=5, minutes=59)) == "12 days 5 h"
    )
