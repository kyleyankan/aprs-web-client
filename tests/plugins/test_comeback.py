"""Comeback alerts: a watched callsign heard again after a long silence."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, select, update

from app.core.config import Settings
from app.core.db import utcnow
from app.main import create_app
from app.models import PluginData, Station
from app.plugins import PluginStore, StoreError, comeback, parse_time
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

    async def saved(self) -> Any:
        """What the plugin has in its store now, as the database holds it."""
        async with self.station.sm() as s:
            text = (
                await s.execute(
                    select(PluginData.value).where(
                        PluginData.plugin == "comeback", PluginData.key == "last_heard"
                    )
                )
            ).scalar_one_or_none()
        return None if text is None else json.loads(text)

    async def until_saved(self, *names: str) -> dict[str, str]:
        async def there() -> bool:
            return set(names) <= set(await self.saved() or {})

        await eventually(there)
        return dict(await self.saved())

    async def age(self, name: str, **silent: float) -> None:
        """Make the app's own record say that name was last heard that long ago."""
        async with self.station.sm() as s:
            long_ago = utcnow() - timedelta(**silent)
            await s.execute(update(Station).where(Station.name == name).values(last_heard=long_ago))
            await s.commit()

    async def forget(self, *names: str) -> None:
        """Drop the app's own record of those names, as it does itself when one has been silent
        for longer than it keeps stations."""
        async with self.station.sm() as s:
            await s.execute(delete(Station).where(Station.name.in_(names)))
            await s.commit()


Start = Callable[..., Any]


@pytest.fixture
async def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Start]:
    """start(COMEBACK_...=value) runs the app with the plugin on.  Calling it again starts the
    app afresh on the same database, as a restart would.  start(plugins="") runs it without."""
    for key in ("CALLS", "WATCH_LIST", "AFTER_HOURS", "FIRST", "APRSIS"):
        monkeypatch.delenv(f"COMEBACK_{key}", raising=False)

    # One TNC address for every start: saved settings remember it across a restart.
    stubs: list[TncStub] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await stubs[-1].handle(reader, writer)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)

    @asynccontextmanager
    async def run(plugins: str = "comeback", **env: str) -> AsyncIterator[Run]:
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
            plugins=plugins,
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


async def test_a_callsign_the_app_has_forgotten_comes_back_with_its_real_silence(start: Start) -> None:
    calls = "W1AW-11, N0BAL-11"
    async with start(COMEBACK_CALLS=calls) as r:
        await r.stub.send("W1AW-11", POSITION)
        await r.stub.send("N0BAL-11", POSITION)
        await r.until_alerts(2)
        # Kept as soon as the alert was raised, not only when the app stops.
        kept = await r.until_saved("W1AW-11", "N0BAL-11")
        assert all(utcnow() - when < timedelta(minutes=1) for when in map(parse_time, kept.values()))
        await r.age("W1AW-11", days=5, minutes=5)
        await r.age("N0BAL-11", days=3, hours=2, minutes=5)

    # What the app itself knows rules over what the plugin kept, which says "a minute ago".
    async with start(COMEBACK_CALLS=calls) as r:
        assert (await r.status())["Silent now"] == "W1AW-11 (5 days), N0BAL-11 (3 days 2 h)"
        kept = await r.until_saved("W1AW-11", "N0BAL-11")
        assert all(utcnow() - when > timedelta(days=3) for when in map(parse_time, kept.values()))
        await r.forget("N0BAL-11")

    # Now only the plugin remembers the balloon.
    async with start(COMEBACK_CALLS=calls) as r:
        assert all(s["name"] != "N0BAL-11" for s in (await r.client.get("/api/stations")).json())
        status = await r.status()
        assert status["Silent now"] == "W1AW-11 (5 days), N0BAL-11 (3 days 2 h)"
        assert "Never heard" not in status and status["Alerts raised"] == 0
        assert await r.saved() == kept  # nothing new to keep
        await r.stub.send("N0BAL-11", POSITION)
        alerts = await r.until_alerts(3)
        assert alerts[2]["station"] == "N0BAL-11"
        assert alerts[2]["text"].startswith("N0BAL-11 is back after 3 days 2 h: last heard ")
        assert alerts[2]["text"].endswith(" UTC, now at 40.123, -75.432 (heard on TNC)")
        assert (await r.status())["Silent now"] == "W1AW-11 (5 days)"

        async def kept_again() -> bool:
            return bool((await r.saved())["N0BAL-11"] != kept["N0BAL-11"])

        await eventually(kept_again)
        now = await r.saved()
        assert list(now) == ["N0BAL-11", "W1AW-11"] and now["W1AW-11"] == kept["W1AW-11"]  # newest first
        await r.forget("N0BAL-11")

    # Forgotten again, but heard a moment ago: no news, where it used to be "the first time".
    async with start(COMEBACK_CALLS=calls) as r:
        assert "Never heard" not in await r.status()
        await r.stub.send("N0BAL-11", POSITION)
        await r.heard("N0BAL-11")
        assert len(await r.alerts()) == 3


async def test_times_are_kept_now_and_then_and_when_the_app_stops(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With COMEBACK_FIRST off the first packet raises no alert, so nothing is kept at once.
    async with start(COMEBACK_CALLS="W1AW-11, N0BAL-11", COMEBACK_FIRST="false") as r:
        assert await r.saved() == {}
        await r.stub.send("N0BAL-11", POSITION)
        await r.heard("N0BAL-11")
        assert await r.alerts() == [] and await r.saved() == {}
    async with start(plugins="") as r:
        assert list(await r.saved()) == ["N0BAL-11"]  # kept as the app stopped
    monkeypatch.setattr(comeback, "SAVE_EVERY", 0.2)
    async with start(COMEBACK_CALLS="W1AW-11, N0BAL-11", COMEBACK_FIRST="false") as r:
        await r.stub.send("W1AW-11", POSITION)
        assert list(await r.until_saved("W1AW-11")) == ["W1AW-11", "N0BAL-11"]
        assert await r.alerts() == []
    # A callsign that is not followed any more is not kept either.
    async with start(COMEBACK_CALLS="W1AW-11", COMEBACK_FIRST="false") as r:
        assert (await r.status())["Following"] == "W1AW-11"
        assert list(await r.saved()) == ["W1AW-11"]


async def test_only_the_names_heard_last_are_kept(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(comeback, "REMEMBER", 2)
    calls = "W1AW-11, W1AW-12, W1AW-13"
    async with start(COMEBACK_CALLS=calls) as r:
        for count, name in enumerate(("W1AW-11", "W1AW-12", "W1AW-13"), 1):
            await r.stub.send(name, POSITION)
            await r.until_alerts(count)

        async def two() -> bool:
            return list(await r.saved()) == ["W1AW-13", "W1AW-12"]

        await eventually(two)
        await r.forget("W1AW-11", "W1AW-12", "W1AW-13")
    async with start(COMEBACK_CALLS=calls) as r:
        assert (await r.status())["Never heard"] == "W1AW-11"
        await r.stub.send("W1AW-12", POSITION)
        await r.heard("W1AW-12")
        assert len(await r.alerts()) == 3
        await r.stub.send("W1AW-11", POSITION)
        again = (await r.until_alerts(4))[3]
        assert again["text"].startswith("W1AW-11 heard for the first time, or the first in a long while")


@pytest.mark.parametrize(
    ("stored", "said_once"),
    [
        ("[1, 2]", "could not be read (expected names and times, found list); starting without them"),
        ('"2026-01-05T12:00:00+00:00"', "could not be read (expected names and times, found str); "),
        ("20260105", "could not be read (expected names and times, found int); "),
        ('{"W1AW-11": 20260105}', "1 of the 1 saved times could not be used and were left out"),
        ("not JSON at all", "could not be read (Expecting value"),
        ("", "could not be read (Expecting value"),
    ],
)
async def test_a_saved_value_that_cannot_be_read_is_as_good_as_none(
    start: Start, caplog: pytest.LogCaptureFixture, stored: str, said_once: str
) -> None:
    async with start(plugins="") as r, r.station.sm() as s:
        s.add(PluginData(plugin="comeback", key="last_heard", value=stored))
        await s.commit()
    with caplog.at_level(logging.WARNING, logger="app.plugins.comeback"):
        async with start(COMEBACK_CALLS="W1AW-11, N0BAL-11") as r:
            status = await r.status()  # running, and without an error
            assert status["Never heard"] == "W1AW-11, N0BAL-11" and "Silent now" not in status
            assert await r.saved() == {}  # put right at once
            await r.stub.send("W1AW-11", POSITION)
            first = (await r.until_alerts(1))[0]
            assert first["text"].startswith("W1AW-11 heard for the first time, or the first in a long while")
            assert list(await r.until_saved("W1AW-11")) == ["W1AW-11"]
    said = [rec.getMessage() for rec in caplog.records if rec.name == "app.plugins.comeback"]
    assert len(said) == 1 and said_once in said[0], said


async def test_what_can_be_read_of_a_saved_value_is_used(
    start: Start, caplog: pytest.LogCaptureFixture
) -> None:
    now = utcnow()
    good = (now - timedelta(days=2, minutes=5)).isoformat()
    elsewhere = (now - timedelta(days=4, minutes=5)).astimezone(timezone(timedelta(hours=2)))
    stored = {
        "W1AW-11": good,
        "W1AW-12": elsewhere.isoformat(),  # the same moment as another time zone writes it
        # Without a time zone: taken as UTC.
        "KD2ABC-12": (now - timedelta(hours=30, minutes=5)).replace(tzinfo=None).isoformat(),
        "N0BAL-11": (now + timedelta(days=1)).isoformat(),  # a time that has not come yet
        "W3XYZ-1": "junk",
        "W3XYZ-2": 7,
        "W3XYZ-3": None,
        "W3XYZ-4": [good],
        "N3OTH": good,  # not followed any more
    }
    async with start(plugins="") as r, r.station.sm() as s:
        s.add(PluginData(plugin="comeback", key="last_heard", value=json.dumps(stored)))
        await s.commit()
    calls = "W1AW-11, W1AW-12, KD2ABC-12, N0BAL-11, W3XYZ-1, W3XYZ-2"
    with caplog.at_level(logging.WARNING, logger="app.plugins.comeback"):
        async with start(COMEBACK_CALLS=calls) as r:
            status = await r.status()
            assert status["Silent now"] == "W1AW-12 (4 days), W1AW-11 (2 days), KD2ABC-12 (30 h)"
            assert status["Never heard"] == "N0BAL-11, W3XYZ-1, W3XYZ-2"
            assert list(await r.saved()) == ["KD2ABC-12", "W1AW-11", "W1AW-12"]
            await r.stub.send("N0BAL-11", POSITION)
            assert (await r.until_alerts(1))[0]["text"].startswith("N0BAL-11 heard for the first time")
            await r.stub.send("KD2ABC-12", POSITION)
            back = (await r.until_alerts(2))[1]["text"]
            assert back.startswith("KD2ABC-12 is back after 30 h: last heard ")
            await r.stub.send("W1AW-12", POSITION)
            back = (await r.until_alerts(3))[2]["text"]
            in_utc = elsewhere.astimezone(UTC)
            assert elsewhere.hour != in_utc.hour
            assert back.startswith(f"W1AW-12 is back after 4 days: last heard {in_utc:%b %-d %H:%M} UTC, now")
    said = [rec.getMessage() for rec in caplog.records if rec.name == "app.plugins.comeback"]
    assert said == ["5 of the 9 saved times could not be used and were left out"]


async def test_alerts_go_on_when_the_times_cannot_be_saved(
    start: Start, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def refuse(self: PluginStore, key: str, value: Any) -> None:
        raise StoreError("the store is full")

    monkeypatch.setattr(PluginStore, "set", refuse)
    with caplog.at_level(logging.WARNING, logger="app.plugins.comeback"):
        async with start(COMEBACK_CALLS="W1AW-11, N0BAL-11") as r:
            await r.stub.send("W1AW-11", POSITION)
            await r.stub.send("N0BAL-11", POSITION)
            assert [a["station"] for a in await r.until_alerts(2)] == ["W1AW-11", "N0BAL-11"]
            await asyncio.sleep(0.2)
            assert (await r.status())["Alerts raised"] == 2  # running, and without an error
            assert await r.saved() is None
    said = [rec.getMessage() for rec in caplog.records if rec.name == "app.plugins.comeback"]
    assert said == ["The times could not be saved for the next start: the store is full"]  # said once


def test_what_is_too_broad_and_how_a_silence_reads() -> None:
    assert too_broad("K3*") and too_broad("*") and too_broad("W1A*-11")
    assert not too_broad("KD2ABC*") and not too_broad("W1AW-11") and not too_broad("W1AW*")
    assert span(timedelta(minutes=45)) == "45 min" and span(timedelta(hours=30)) == "30 h"
    assert (
        span(timedelta(days=2)) == "2 days" and span(timedelta(days=12, hours=5, minutes=59)) == "12 days 5 h"
    )
