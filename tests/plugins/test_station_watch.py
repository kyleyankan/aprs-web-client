"""The plugins that watch the station itself: digipeater watch, noise and coverage watch, the
daily digest, and unusual packets (what counts as unusual is in test_unusual.py)."""

import asyncio
import logging
import socket
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update

from app.core.config import Settings
from app.main import create_app
from app.models import Alert, HeardStation, Message, Packet, PluginData, Station
from app.plugins import PluginContext, PluginStore
from app.plugins.digiwatch import DigiWatchPlugin
from app.plugins.telegram import TelegramPlugin
from app.services import heard
from app.services.station import AprsStation
from scripts.fake_telegram import FakeTelegram
from tests.api.test_integration import TncStub, eventually

TOKEN = "123456:TEST-ONLY-not-a-real-token"
CHAT = -1001
POSITION = "!4007.40N/07525.93W-Test"


class Run:
    def __init__(self, app: FastAPI, client: httpx.AsyncClient, stub: TncStub, fake: FakeTelegram) -> None:
        self.app, self.client, self.stub, self.fake = app, client, stub, fake
        self.station: AprsStation = app.state.station

    def plugin(self, name: str) -> Any:
        entry = self.app.state.plugins.entries[name]
        assert entry.state == "running", (entry.state, entry.error)
        return entry.plugin

    async def state(self, name: str) -> dict[str, Any]:
        plugins = (await self.client.get("/api/plugins")).json()["plugins"]
        return dict(next(p for p in plugins if p["name"] == name))

    async def alerts(self, kind: str) -> list[str]:
        got = (await self.client.get("/api/alerts")).json()
        return [a["text"] for a in reversed(got) if a["kind"] == kind]

    async def until_alerts(self, kind: str, count: int) -> list[str]:
        async def enough() -> bool:
            return len(await self.alerts(kind)) >= count

        await eventually(enough)
        return await self.alerts(kind)

    @property
    def conn(self) -> str:
        return str(self.station.cfg.tncs[0].id)

    async def log(self, when: datetime, source: str, path: str = "", via: str = "", count: int = 1) -> None:
        """Put packets in the log as if they had been heard at ``when``."""
        async with self.station.sm() as s:
            for i in range(count):
                s.add(
                    Packet(
                        ts=when + timedelta(seconds=i),
                        direction="rx",
                        source=source,
                        dest="APRS",
                        path=path,
                        info=POSITION,
                        ptype="position",
                        tnc="TNC",
                        via=via or self.conn,
                        duplicate=False,
                    )
                )
            await s.commit()

    def store(self, plugin: str) -> PluginStore:
        """What a plugin has stored, read from the database anew (the plugin need not run)."""
        return PluginContext(plugin, self.station, {}).store

    async def spoil(self, plugin: str, key: str, text: str) -> None:
        """Leave something under a plugin's key that is not even JSON, as a slip of the hand in
        the database would."""
        await self.store(plugin).set(key, None)
        async with self.station.sm() as s:
            await s.execute(
                update(PluginData)
                .where(PluginData.plugin == plugin, PluginData.key == key)
                .values(value=text)
            )
            await s.commit()

    async def settle(self) -> None:
        """Give the station a position, and a second radio that is switched on but never
        connects: nothing listens where it points."""
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            port = unused.getsockname()[1]
        cfg = (await self.client.get("/api/config")).json()
        second = {"id": "rx2", "name": "Second", "host": "127.0.0.1", "port": port}
        cfg |= {"tncs": [cfg["tncs"][0], second], "beacon_lat": 40.0, "beacon_lon": -75.0}
        assert (await self.client.put("/api/config", json=cfg | {"beacon_enabled": False})).status_code == 200
        await eventually(lambda: _is(self.station.tncs[self.conn].connected))


Start = Callable[..., Any]


@pytest.fixture
async def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Start]:
    """start("digiwatch", DIGIWATCH_...=value) runs the app with those plugins on.  Calling it
    again starts the app afresh on the same database."""
    for key in list(__import__("os").environ):
        if key.split("_")[0] in ("DIGIWATCH", "COVERAGE", "DIGEST", "TELEGRAM", "COMEBACK", "UNUSUAL"):
            monkeypatch.delenv(key)
    fake = FakeTelegram(TOKEN, max_wait=0.2)
    monkeypatch.setattr(TelegramPlugin, "transport", httpx.ASGITransport(app=fake.app))
    stubs: list[TncStub] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await stubs[-1].handle(reader, writer)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)

    @asynccontextmanager
    async def run(plugins: str, **env: str) -> AsyncIterator[Run]:
        if "telegram" in plugins:
            env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": str(CHAT), **env}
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
                yield Run(app, client, stub, fake)

    yield run
    server.close()


# ------------------------------------------------------------ digipeater watch
async def test_digipeater_watch_says_when_one_goes_silent_and_when_it_is_back(start: Start) -> None:
    async with start("digiwatch", DIGIWATCH_CALLS="w3digi-1", DIGIWATCH_AFTER_HOURS="1") as r:
        watch = r.plugin("digiwatch")
        assert (await r.state("digiwatch"))["status"]["Watching"] == "W3DIGI-1 (not heard yet)"
        await watch.check()  # never heard: nothing to say
        # Somebody's packet, repeated by the digipeater: our radio heard the digipeater.
        await r.stub.send_path("W1AW", POSITION, ["W3DIGI-1*", "WIDE2-1"])

        async def heard_it() -> bool:
            return "W3DIGI-1" in watch.last_heard

        await eventually(heard_it)
        await watch.check()
        assert await r.alerts("digiwatch") == []

        # Two hours of silence from it, while the radio heard nothing else either: no alert,
        # because that is the radio's problem (and the app's own warning).
        two_hours_ago = datetime.now(UTC) - timedelta(hours=2)
        watch.last_heard["W3DIGI-1"] = watch.last_radio_packet = two_hours_ago
        await watch.check()
        assert await r.alerts("digiwatch") == []
        # The radio hears others, straight from them, but not the digipeater.
        await r.stub.send("W1AW", POSITION)
        await eventually(lambda: _is(watch.last_radio_packet > two_hours_ago))
        await watch.check()
        await watch.check()  # said once
        silent = await r.until_alerts("digiwatch", 1)
        assert len(silent) == 1
        assert silent[0].startswith("W3DIGI-1 has not been heard by your radios for 2 h (last on ")
        status = (await r.state("digiwatch"))["status"]
        assert status["Silent now"].startswith("W3DIGI-1 (for 2 h") and status["Alerts raised"] == 1

        # Its own beacon, heard directly: it is back.
        await r.stub.send_path("W3DIGI-1", POSITION, [])
        back = await r.until_alerts("digiwatch", 2)
        assert back[1].startswith("W3DIGI-1 is back: your radios hear it again after 2 h")
        assert "Silent now" not in (await r.state("digiwatch"))["status"]

    async with start("digiwatch", DIGIWATCH_CALLS="not a call!") as r:
        state = await r.state("digiwatch")
        assert state["state"] == "failed" and "is not a callsign" in state["error"]


async def _is(value: bool) -> bool:
    return value


async def test_digipeater_watch_picks_the_busiest_from_the_heard_log(start: Start) -> None:
    async with start("digiwatch", DIGIWATCH_TOP="2") as r:
        watch = r.plugin("digiwatch")
        assert watch.watched == []
        assert (await r.state("digiwatch"))["status"]["Watching"].startswith("nothing yet")
        now = datetime.now(UTC)
        month = heard.month_of(now)
        async with r.station.sm() as s:
            for call, relayed, conn, ago_h in (
                ("W3BIG-1", 500, r.conn, 0.2),
                ("W3MID-1", 60, r.conn, 9),
                ("W3SMALL-1", 5, r.conn, 1),  # too few to depend on
                ("W3LOW-1", 30, r.conn, 1),  # third: only two are picked
                ("W3NET-1", 900, "is1", 1),  # heard through the internet, not a radio
            ):
                when = now - timedelta(hours=ago_h)
                s.add(HeardStation(conn=conn, month=month, call=call, relayed=relayed, last_heard=when))
            await s.commit()
        await watch.choose()
        assert watch.picked == ["W3BIG-1", "W3MID-1"]
        status = (await r.state("digiwatch"))["status"]
        assert status["Picked from the heard log"] == "W3BIG-1, W3MID-1"
        assert status["Watching"] == "W3BIG-1 (12 min ago), W3MID-1 (9 h ago)"
        # Already silent when it was picked up: said once the radio is known to be hearing.
        await r.stub.send("W1AW", POSITION)
        await eventually(lambda: _is(watch.last_radio_packet is not None))
        await watch.check()
        assert [a.split()[0] for a in await r.until_alerts("digiwatch", 1)] == ["W3MID-1"]

    # Started with one already silent: it is shown, not announced again.
    async with start("digiwatch", DIGIWATCH_TOP="2") as r:
        watch = r.plugin("digiwatch")
        assert list(watch.down) == ["W3MID-1"]
        await r.stub.send("W1AW", POSITION)
        await eventually(lambda: _is(watch.last_radio_packet is not None))
        await watch.check()
        assert len(await r.alerts("digiwatch")) == 1


async def heard_log_says(r: Run, call: str, hours_ago: float) -> None:
    """Make the heard log say the radio last heard a transmitter that long ago."""
    when = datetime.now(UTC) - timedelta(hours=hours_ago)
    async with r.station.sm() as s:
        row = (await s.execute(select(HeardStation).where(HeardStation.call == call))).scalar_one_or_none()
        if row is None:
            s.add(HeardStation(conn=r.conn, month=heard.month_of(when), call=call, last_heard=when))
        else:
            row.last_heard = when
        await s.commit()


async def radio_is_hearing(r: Run, watch: Any) -> None:
    """The radio hears somebody, straight from them: it works, so silence means something."""
    before = watch.last_radio_packet
    await r.stub.send_path("W1AW", POSITION, [])
    await eventually(lambda: _is(watch.last_radio_packet is not None and watch.last_radio_packet != before))


async def test_digipeater_watch_knows_after_a_restart_which_ones_it_had_announced(start: Start) -> None:
    env = {"DIGIWATCH_CALLS": "W3OLD-1,W3NEW-1,W3UP-1", "DIGIWATCH_AUTO": "false"}
    async with start("") as r:  # the heard log from before the plugin was switched on
        await heard_log_says(r, "W3OLD-1", 9)
        await heard_log_says(r, "W3NEW-1", 5)
        await heard_log_says(r, "W3UP-1", 0.2)

    # The first run ever: one that is already silent is shown, not announced.
    async with start("digiwatch", **env) as r:
        watch = r.plugin("digiwatch")
        assert list(watch.down) == ["W3OLD-1"]
        await radio_is_hearing(r, watch)
        await watch.check()
        assert await r.alerts("digiwatch") == []
        assert (await r.state("digiwatch"))["status"]["Silent now"].startswith("W3OLD-1 (for 9 h")
        # The app is stopped for a while, and W3NEW-1 passes the six hours meanwhile.
        await heard_log_says(r, "W3NEW-1", 7)

    async with start("digiwatch", **env) as r:
        watch = r.plugin("digiwatch")
        assert list(watch.down) == ["W3OLD-1"]  # the one it had shown before, and only that one
        status = (await r.state("digiwatch"))["status"]
        assert status["Watching"].startswith("W3NEW-1 (7 h ago), W3UP-1 (")
        assert status["Silent now"].startswith("W3OLD-1 (for 9 h")
        # The packet log says the radio was hearing a moment ago, so its silence means something.
        assert datetime.now(UTC) - watch.last_radio_packet < timedelta(minutes=1)
        await watch.check()
        await watch.check()  # said once
        silent = await r.until_alerts("digiwatch", 1)
        assert len(silent) == 1
        assert silent[0].startswith("W3NEW-1 has not been heard by your radios for 7 h (last on ")
        assert list(watch.down) == ["W3OLD-1", "W3NEW-1"]
        # The old one is heard again: its own beacon.
        await r.stub.send_path("W3OLD-1", POSITION, [])
        back = await r.until_alerts("digiwatch", 2)
        assert back[1].startswith("W3OLD-1 is back: your radios hear it again after 9 h")
        await eventually(lambda: _is(list(watch.down) == ["W3NEW-1"]))
        stored = await r.store("digiwatch").get("down")
        assert list(stored) == ["W3NEW-1"] and datetime.fromisoformat(stored["W3NEW-1"]).tzinfo is not None
        await heard_log_says(r, "W3OLD-1", 0)  # the heard log has it too, a few minutes later

    # The one that was announced is not announced again, and the one that is back is not silent.
    async with start("digiwatch", **env) as r:
        watch = r.plugin("digiwatch")
        assert list(watch.down) == ["W3NEW-1"]
        await radio_is_hearing(r, watch)
        await watch.check()
        assert len(await r.alerts("digiwatch")) == 2
        status = (await r.state("digiwatch"))["status"]
        assert status["Silent now"].startswith("W3NEW-1 (for 7 h") and status["Alerts raised"] == 0

    # One that is no longer watched is forgotten.
    async with start("digiwatch", DIGIWATCH_CALLS="W3OLD-1,W3UP-1", DIGIWATCH_AUTO="false") as r:
        assert r.plugin("digiwatch").down == {}
        assert await r.store("digiwatch").get("down") == {}


async def switch_radio(r: Run, on: bool) -> None:
    cfg = (await r.client.get("/api/config")).json()
    cfg["tncs"][0]["enabled"] = on
    assert (await r.client.put("/api/config", json=cfg)).status_code == 200


async def test_digipeater_watch_keeps_what_it_said_while_no_radio_is_on(start: Start) -> None:
    async with start("digiwatch") as r:
        watch = r.plugin("digiwatch")
        async with r.station.sm() as s:
            when = datetime.now(UTC) - timedelta(hours=9)
            s.add(
                HeardStation(
                    conn=r.conn, month=heard.month_of(when), call="W3OLD-1", relayed=500, last_heard=when
                )
            )
            await s.commit()
        await watch.choose()
        await radio_is_hearing(r, watch)
        await watch.check()
        assert len(await r.until_alerts("digiwatch", 1)) == 1 and list(watch.down) == ["W3OLD-1"]
        # The radio is switched off (work on the antenna, say), and the plugin starts again then.
        await switch_radio(r, False)
        await watch.start()
        assert list(watch.down) == ["W3OLD-1"]  # nothing can be judged, and nothing is forgotten
        assert list(await r.store("digiwatch").get("down")) == ["W3OLD-1"]
        await switch_radio(r, True)
        await r.log(datetime.now(UTC), "W1AW")  # the radio hears again
        await watch.choose()
        await watch.check()
        assert watch.picked == ["W3OLD-1"] and len(await r.alerts("digiwatch")) == 1  # not said twice

    async with start("digiwatch") as r:
        watch = r.plugin("digiwatch")
        assert list(watch.down) == ["W3OLD-1"]
        await radio_is_hearing(r, watch)
        await watch.check()
        assert len(await r.alerts("digiwatch")) == 1


async def test_digipeater_watch_announces_one_that_came_back_and_went_silent_while_stopped(
    start: Start,
) -> None:
    async with start("") as r:
        # Announced two days ago; heard again since, and silent for ten hours now.
        announced = datetime.now(UTC) - timedelta(days=2)
        await r.store("digiwatch").set("down", {"W3DIGI-1": announced.isoformat()})
        await heard_log_says(r, "W3DIGI-1", 10)
        await r.log(datetime.now(UTC), "W1AW")  # the radio was hearing when the app stopped
    async with start("digiwatch", DIGIWATCH_CALLS="W3DIGI-1", DIGIWATCH_AUTO="false") as r:
        watch = r.plugin("digiwatch")
        assert watch.down == {}
        await watch.check()
        silent = await r.until_alerts("digiwatch", 1)
        assert silent[0].startswith("W3DIGI-1 has not been heard by your radios for 10 h (last on ")
        assert list(watch.down) == ["W3DIGI-1"]


async def test_digipeater_watch_reads_the_heard_log_again_before_its_first_check(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with start("") as r:
        await heard_log_says(r, "W3OLD-1", 9)
        await r.store("digiwatch").set("down", {})  # an earlier run, with nothing silent
        await r.log(datetime.now(UTC), "W1AW")  # the radio was hearing when the app stopped
    monkeypatch.setattr(DigiWatchPlugin, "CHECK_S", 1.0)
    async with start("digiwatch", DIGIWATCH_CALLS="W3OLD-1", DIGIWATCH_AUTO="false") as r:
        watch = r.plugin("digiwatch")
        assert watch.down == {} and datetime.now(UTC) - watch.last_heard["W3OLD-1"] > timedelta(hours=8)
        # It was in fact heard just before the app stopped: the heard log, which runs a few
        # minutes behind, says so only now.
        await heard_log_says(r, "W3OLD-1", 0)
        await eventually(lambda: _is(datetime.now(UTC) - watch.last_heard["W3OLD-1"] < timedelta(hours=1)))
        await asyncio.sleep(0.1)  # the check that follows
        assert await r.alerts("digiwatch") == [] and watch.down == {}


async def test_digipeater_watch_starts_whatever_its_store_holds(
    start: Start, caplog: pytest.LogCaptureFixture
) -> None:
    env = {"DIGIWATCH_CALLS": "W3OLD-1,W3NEW-1,W3UP-1,W3ODD-1", "DIGIWATCH_AUTO": "false"}
    recent = (datetime.now(UTC) - timedelta(hours=7)).isoformat()
    for kept in (["W3OLD-1"], "W3OLD-1", 7, "{not JSON"):
        async with start("") as r:
            await heard_log_says(r, "W3OLD-1", 9)
            if kept == "{not JSON":
                await r.spoil("digiwatch", "down", kept)
            else:
                await r.store("digiwatch").set("down", kept)
        caplog.clear()
        # Nothing it can read: the same as a first run, and what it then stores is in order.
        with caplog.at_level(logging.WARNING, logger="app.plugins.digiwatch"):
            async with start("digiwatch", **env) as r:
                watch = r.plugin("digiwatch")
                assert list(watch.down) == ["W3OLD-1"], kept
                stored = await r.store("digiwatch").get("down")
                assert list(stored) == ["W3OLD-1"]
                assert datetime.fromisoformat(stored["W3OLD-1"]) == watch.down["W3OLD-1"]
        said = [rec.getMessage() for rec in caplog.records if rec.name == "app.plugins.digiwatch"]
        assert len(said) == 1 and said[0].endswith("starting without it"), kept

    # Entries it cannot read are left out, as is one that is not watched (any more) and one the
    # heard log says was heard since; the others count.
    async with start("") as r:
        await heard_log_says(r, "W3NEW-1", 8)
        await heard_log_says(r, "W3UP-1", 0.5)
        mixed = {
            "W3OLD-1": "last Tuesday",
            "W3NEW-1": recent,
            "W3GONE-1": recent,
            "W3UP-1": recent,
            "W3ODD-1": 20260105,  # a number is not a time, though it could be read as a date
        }
        await r.store("digiwatch").set("down", mixed)
    async with start("digiwatch", **env) as r:
        watch = r.plugin("digiwatch")
        assert list(watch.down) == ["W3NEW-1"]
        await radio_is_hearing(r, watch)
        await watch.check()
        said = await r.until_alerts("digiwatch", 1)
        assert [a.split()[0] for a in said] == ["W3OLD-1"]
        assert list(await r.store("digiwatch").get("down")) == ["W3NEW-1", "W3OLD-1"]


# ---------------------------------------------------- noise and coverage watch
async def test_coverage_watch_compares_with_the_same_hours_on_earlier_days(start: Start) -> None:
    async with start("coverage") as r:
        watch = r.plugin("coverage")
        now = datetime.now(UTC)
        middle = now - timedelta(minutes=90)  # the middle of the three hours judged
        stations = [f"W3ST{i}" for i in range(10)]

        async def a_usual_stretch(when: datetime) -> None:
            for call in stations:  # 40 packets from 10 stations, each heard directly
                await r.log(when, call, count=4)

        for back in (1, 2):
            await a_usual_stretch(middle - timedelta(days=back))
        await r.log(now - timedelta(days=2, hours=4), "W3ST0")  # where the log begins
        await r.log(middle, "W3ST0", count=6)
        await r.log(middle, "W3ST1", count=4)

        # Just connected: nothing is judged.
        await watch.check(now)
        line = (await r.state("coverage"))["status"]["TNC"]
        assert line.startswith("10 packets from 2 stations (2 direct) in the last 3 h")
        assert line.endswith("not judged yet: connected for less than 3 h")
        r.station.tncs[r.conn].connected_since = time.time() - 4 * 3600
        # Two earlier days are not enough to call anything usual.
        await watch.check(now)
        assert (await r.state("coverage"))["status"]["TNC"].endswith(
            "needs 3 earlier days to compare with, has 2"
        )
        for back in (3, 4):
            await a_usual_stretch(middle - timedelta(days=back))

        await watch.check(now)
        await watch.check(now)  # said once
        low = await r.until_alerts("coverage", 1)
        assert low == [
            "TNC is hearing less than usual: 10 packets from 2 stations in the last 3 h, where about 40 "
            "from 10 is usual at this time of day. Noise, the antenna or the feedline are the usual causes."
        ]
        status = (await r.state("coverage"))["status"]
        assert status["TNC"].endswith("usual at this time of day: 40 from 10 (10 direct); 25% of usual, LOW")
        assert status["Alerts below"].startswith("50%") and status["Alerts raised"] == 1

        # A little better is not "back": it has to clear the limit by a margin.
        await r.log(middle, "W3ST2", count=12)  # 22 of 40: 55%
        await watch.check(now)
        assert len(await r.alerts("coverage")) == 1
        for call in stations[3:]:
            await r.log(middle, call, count=3)  # 43 of 40
        await watch.check(now)
        back = await r.until_alerts("coverage", 2)
        assert back[1] == "TNC is back to its usual level: 43 packets from 10 stations in the last 3 h."

    # As many packets as ever, but nearly all of them through a digipeater: the reach has shrunk.
    async with start("coverage", COVERAGE_BELOW_PERCENT="40") as r:
        watch = r.plugin("coverage")
        r.station.tncs[r.conn].connected_since = time.time() - 4 * 3600
        later = datetime.now(UTC) + timedelta(hours=6)  # a stretch with nothing in it yet
        middle = later - timedelta(minutes=90)
        for back in (1, 2, 3):
            for call in stations:
                await r.log(middle - timedelta(days=back), call, count=4)
        for call in stations[:3]:
            await r.log(middle, call, count=4)
        for call in stations[3:]:
            await r.log(middle, call, path="W3DIGI-1*,WIDE2-1", count=4)
        await watch.check(later)
        alerts = await r.alerts("coverage")
        assert alerts[-1] == (
            "TNC is hearing fewer stations directly than usual: 3 in the last 3 h, where about 10 is "
            "usual at this time of day. Its reach has shrunk: look for noise or an antenna problem."
        )
        line = (await r.state("coverage"))["status"]["TNC"]
        assert line.startswith("40 packets from 10 stations (3 direct)")
        assert line.endswith("100% of usual, but few stations directly")

    async with start("coverage", COVERAGE_BELOW_PERCENT="half") as r:
        assert (await r.state("coverage"))["state"] == "failed"


async def test_coverage_watch_knows_after_a_restart_which_radio_was_low(start: Start) -> None:
    now = datetime.now(UTC)
    middle = now - timedelta(minutes=90)
    stations = [f"W3ST{i}" for i in range(10)]
    low_text = (
        "TNC is hearing less than usual: 10 packets from 2 stations in the last 3 h, where about 40 "
        "from 10 is usual at this time of day. Noise, the antenna or the feedline are the usual causes."
    )
    async with start("coverage") as r:
        watch = r.plugin("coverage")
        r.station.tncs[r.conn].connected_since = time.time() - 4 * 3600
        for back in (1, 2, 3, 4):
            for call in stations:  # 40 packets from 10 stations on each earlier day
                await r.log(middle - timedelta(days=back), call, count=4)
        await r.log(middle, "W3ST0", count=6)
        await r.log(middle, "W3ST1", count=4)
        await watch.check(now)
        assert await r.until_alerts("coverage", 1) == [low_text]
        stored = await r.store("coverage").get("low")
        assert list(stored) == [f"{r.conn}|packets"]
        assert datetime.fromisoformat(stored[f"{r.conn}|packets"]) == now

    # Still low when the app is back: shown as low, not announced a second time.
    async with start("coverage") as r:
        watch = r.plugin("coverage")
        assert watch.low == {(r.conn, "packets"): now}
        r.station.tncs[r.conn].connected_since = time.time() - 4 * 3600
        await watch.check(now)
        await r.log(middle, "W3ST2", count=12)  # 22 of 40: a little better is not "back"
        await watch.check(now)
        assert await r.alerts("coverage") == [low_text]
        status = (await r.state("coverage"))["status"]
        assert status["TNC"].endswith("55% of usual, LOW") and status["Alerts raised"] == 0

    # It recovers after yet another restart: that is still said.
    async with start("coverage") as r:
        watch = r.plugin("coverage")
        r.station.tncs[r.conn].connected_since = time.time() - 4 * 3600
        for call in stations[3:]:
            await r.log(middle, call, count=3)  # 43 of 40
        await watch.check(now)
        back = await r.until_alerts("coverage", 2)
        assert back[1] == "TNC is back to its usual level: 43 packets from 10 stations in the last 3 h."
        assert watch.low == {} and await r.store("coverage").get("low") == {}

    async with start("coverage") as r:
        watch = r.plugin("coverage")
        r.station.tncs[r.conn].connected_since = time.time() - 4 * 3600
        await watch.check(now)
        assert watch.low == {} and len(await r.alerts("coverage")) == 2


async def test_coverage_watch_shows_the_reach_and_what_keeps_it_from_judging(start: Start) -> None:
    async with start("coverage", COVERAGE_UNITS="km") as r:
        watch = r.plugin("coverage")
        await r.settle()
        now = datetime.now(UTC)
        middle = now - timedelta(minutes=90)
        for back in (1, 2, 3, 4):
            for i in range(10):
                await r.log(middle - timedelta(days=back), f"W3ST{i}", count=4)
        await r.log(middle, "W3ST0", count=6)
        await r.log(middle, "W3ST1", count=4)
        await r.log(middle, "W3ST2", path="W3DIGI-1*,WIDE2-1", count=2)
        async with r.station.sm() as s:
            # One degree north is 111 km; the farthest of them came through a digipeater.
            for name, lat in (("W3ST0", 40.1), ("W3ST1", 41.0), ("W3ST2", 43.0)):
                s.add(Station(name=name, source=name, lat=lat, lon=-75.0, first_heard=now, last_heard=now))
            await s.commit()
        r.station.tncs[r.conn].connected_since = time.time() - 4 * 3600
        quiet = "TNC has heard nothing for 2 hours."
        r.station.health = [
            {"kind": "quiet", "conn": r.conn, "name": "TNC", "text": quiet, "since": now.isoformat()}
        ]
        seen = "12 packets from 3 stations (2 direct) in the last 3 h, farthest direct 111 km (W3ST1)"
        usual = "usual at this time of day: 40 from 10 (10 direct)"

        # The app's own warning for that radio is up: the plugin adds nothing to it.
        await watch.check(now)
        status = (await r.state("coverage"))["status"]
        assert status["TNC"] == f"{seen}; {usual}; the app's own warning for a quiet radio is up"
        assert status["Second"] == (
            "0 packets from 0 stations (0 direct) in the last 3 h; not judged: the radio is not connected"
        )
        assert await r.alerts("coverage") == []
        r.station.health = []
        await watch.check(now)
        assert (await r.state("coverage"))["status"]["TNC"] == f"{seen}; {usual}; 30% of usual, LOW"
        assert len(await r.until_alerts("coverage", 1)) == 1


async def test_coverage_watch_starts_whatever_its_store_holds(
    start: Start, caplog: pytest.LogCaptureFixture
) -> None:
    since = datetime.now(UTC) - timedelta(hours=5)
    for kept in (["tnc1|packets"], "tnc1|packets", 7, "{not JSON"):
        async with start("") as r:
            if kept == "{not JSON":
                await r.spoil("coverage", "low", kept)
            else:
                await r.store("coverage").set("low", kept)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="app.plugins.coverage"):
            async with start("coverage") as r:
                assert r.plugin("coverage").low == {}, kept
                assert await r.store("coverage").get("low") == {}  # put in order
        said = [rec.getMessage() for rec in caplog.records if rec.name == "app.plugins.coverage"]
        assert len(said) == 1 and said[0].endswith("starting without it"), kept

    # What it can read counts; the rest is left out, as is a connection that is not a radio
    # (any more).
    async with start("") as r:
        conn = r.conn
        mixed = {
            f"{conn}|direct": since.isoformat(),
            f"{conn}|packets": "since lunch",
            f"{conn}|noise": since.isoformat(),
            conn: since.isoformat(),
            "old9|packets": since.isoformat(),
            f"{conn}|": 5,
        }
        await r.store("coverage").set("low", mixed)
    async with start("coverage") as r:
        assert r.plugin("coverage").low == {(conn, "direct"): since}
        assert await r.store("coverage").get("low") == {f"{conn}|direct": since.isoformat()}


# ---------------------------------------------------------------- daily digest
async def test_daily_digest(start: Start) -> None:
    async with start("") as r:
        # Today's was sent already, so none is sent on its own while this runs, whatever the
        # time of day.
        await r.store("digest").set("last_sent", datetime.now(UTC).isoformat())
    async with start("digest,telegram", DIGEST_TZ="America/New_York") as r:
        digest = r.plugin("digest")
        cfg = (await r.client.get("/api/config")).json()
        cfg = cfg | {"beacon_lat": 40.0, "beacon_lon": -75.0, "beacon_enabled": False}
        assert (await r.client.put("/api/config", json=cfg)).status_code == 200
        now = datetime.now(UTC)
        hour = timedelta(hours=1)
        await r.log(now - 2 * hour, "W3NEAR", count=30)
        await r.log(now - 3 * hour, "W3FAR-9", count=10)
        await r.log(now - 3 * hour, "W3RELAY", path="W3DIGI-1*,WIDE2-1", count=5)
        await r.log(now - 4 * hour, "K9NET", path="TCPIP*,qAC,T2TEST", via="is1", count=55)
        await r.log(now - 30 * hour, "W3NEAR", count=50)  # the day before: 50 packets
        await r.log(now - 60 * hour, "W3NEAR")  # the log goes back far enough to compare
        async with r.station.sm() as s:
            for name, lat, lon, first in (
                ("W3NEAR", 40.1, -75.0, now - 40 * hour),
                ("W3FAR-9", 41.0, -75.0, now - 3 * hour),  # 1 degree north: 111 km, 69 miles
                ("W3RELAY", 43.0, -75.0, now - 3 * hour),  # farther, but heard through a digipeater
                ("K9NET", 30.0, -90.0, now - 4 * hour),  # far away, over the internet
            ):
                s.add(Station(name=name, source=name, lat=lat, lon=lon, first_heard=first, last_heard=now))
            for direction, status in (
                ("in", "received"),
                ("in", "received"),
                ("out", "acked"),
                ("out", "failed"),
            ):
                s.add(
                    Message(
                        ts=now - hour,
                        direction=direction,
                        source="W3NEAR" if direction == "in" else "N0TEST-5",
                        addressee="N0TEST-5" if direction == "in" else "W3NEAR",
                        peer="W3NEAR",
                        text="Hello",
                        status=status,
                        read=True,
                    )
                )
            s.add(Alert(ts=now - hour, kind="watch", station="W3NEAR", text="W3NEAR heard", read=True))
            await s.commit()

        text, short = await digest.compose(now)
        local = now.astimezone(digest.tz)
        assert text.splitlines() == [
            f"📊 N0TEST-5 daily digest · {local:%a %b %-d}",
            "Heard 100 packets from 4 stations (+100% on the day before)",
            "TNC 45 (3 stations) · is1 55 (1 stations)",
            "New stations: 3 (W3FAR-9, W3RELAY, K9NET)",
            "Farthest heard directly: W3FAR-9, 69 mi on TNC",
            "Messages: 2 received, 2 sent (1 never acknowledged)",
            "Transmitted 0 packets",
            "Alerts: 1 watch",
            "No trouble showing now.",
        ]
        assert short == (
            "Daily digest: 100 packets from 4 stations in 24 h, 3 new, farthest direct 69 mi (W3FAR-9), "
            "2 messages received"
        )

        # Sent: the short line on the bell, the whole of it in the Telegram chat.
        await digest.send(now)
        assert await r.until_alerts("digest", 1) == [short]

        async def posted() -> bool:
            return bool(r.fake.sent)

        await eventually(posted)
        assert r.fake.sent[0]["text"] == text
        status = (await r.state("digest"))["status"]
        assert status["Sent daily at"] == "08:00 (America/New_York)" and status["Digests sent"] == 1
        assert status["It said"] == short and "Next" in status

        # 08:00 in New York, summer and winter, and across the change of the clocks.
        assert digest.due_after(datetime(2026, 12, 16, 12, 0, tzinfo=UTC)) == datetime(
            2026, 12, 16, 13, 0, tzinfo=UTC
        )
        assert digest.due_after(datetime(2026, 12, 16, 13, 0, tzinfo=UTC)) == datetime(
            2026, 12, 17, 13, 0, tzinfo=UTC
        )
        assert digest.due_after(datetime(2027, 3, 13, 14, 0, tzinfo=UTC)) == datetime(
            2027, 3, 14, 12, 0, tzinfo=UTC
        )

    async with start("digest", DIGEST_AT="8 o'clock") as r:
        assert (await r.state("digest"))["error"] == "DIGEST_AT must be a time such as 08:00"
    async with start("digest", DIGEST_AT="08:00", DIGEST_TZ="Mars/Olympus") as r:
        assert "is not a time zone" in (await r.state("digest"))["error"]


async def test_daily_digest_is_sent_at_its_time_and_once(start: Start) -> None:
    # The app starts a minute after the digest was due: the missed one is sent now.
    due = datetime.now(UTC) - timedelta(minutes=1)
    env = {"DIGEST_AT": f"{due:%H:%M}", "DIGEST_TZ": "UTC", "DIGEST_UNITS": "km"}
    async with start("digest", **env) as r:
        sent = await r.until_alerts("digest", 1)
        assert sent[0].startswith("Daily digest: 0 packets from 0 stations in 24 h, 0 new")
    # A restart later that morning does not send it again.
    async with start("digest", **env) as r:
        await asyncio.sleep(0.5)
        assert len(await r.alerts("digest")) == 1
        assert (await r.state("digest"))["status"]["Digests sent"] == 0


async def test_daily_digest_names_the_trouble_and_counts_every_new_station(start: Start) -> None:
    not_now = datetime.now(UTC) + timedelta(hours=12)  # no digest is due while this runs
    async with start("digest", DIGEST_AT=f"{not_now:%H:%M}", DIGEST_TZ="UTC", DIGEST_UNITS="km") as r:
        digest = r.plugin("digest")
        await r.settle()
        now = datetime.now(UTC)
        hour = timedelta(hours=1)
        await r.log(now - 2 * hour, "W3NEAR", count=3)
        await r.log(now - 3 * hour, "W3FAR-9", via="rx2", count=2)
        async with r.station.sm() as s:
            old = now - 40 * hour
            for name, lat in (("W3NEAR", 41.0), ("W3FAR-9", 42.0)):  # 111 km and 222 km north
                s.add(Station(name=name, source=name, lat=lat, lon=-75.0, first_heard=old, last_heard=now))
            for i in range(1203):  # more than the plugin API hands out unless asked
                first = now - timedelta(seconds=i + 1)
                s.add(Station(name=f"W3N{i}", source=f"W3N{i}", first_heard=first, last_heard=now))
            await s.commit()
        unheard = (
            "Nobody is repeating you: none of the 8 packets sent by radio in the last 6 hours was heard "
            "back from a digipeater or an iGate"
        )
        r.station.health = [
            {
                "kind": "unheard",
                "conn": "",
                "name": "Transmit",
                "text": f"{unheard}. Check transmit power, the antenna and the path.",
                "since": now.isoformat(),
            }
        ]
        text, short = await digest.compose(now)
        assert text.splitlines()[1:] == [
            "Heard 5 packets from 2 stations",
            "TNC 3 (1 stations) · Second 2 (1 stations)",
            "New stations: 1203 (W3N0, W3N1, W3N2, W3N3, W3N4 and 1198 more)",
            "Farthest heard directly: W3FAR-9, 222 km on Second",
            "Messages: 0 received, 0 sent",
            "Transmitted 0 packets",
            f"Trouble now: {unheard}; Second is not connected",
        ]
        whole = (
            "Daily digest: 5 packets from 2 stations in 24 h, 1203 new, farthest direct 222 km (W3FAR-9), "
            f"0 messages received. Trouble: {unheard}; Second is not connected"
        )
        assert short == whole[:255]  # an alert's text holds no more


async def digest_decided(r: Run) -> Any:
    """The digest plugin, once it has decided whether to send the digest that was missed."""
    digest = r.plugin("digest")
    await eventually(lambda: _is(digest.next is not None))
    return digest


def digest_due_a_minute_ago() -> dict[str, str]:
    due = datetime.now(UTC) - timedelta(minutes=1)
    return {"DIGEST_AT": f"{due:%H:%M}", "DIGEST_TZ": "UTC"}


async def test_daily_digest_is_not_sent_again_when_its_alert_was_cleared(start: Start) -> None:
    env = digest_due_a_minute_ago()
    async with start("digest", **env) as r:
        digest = await digest_decided(r)
        assert len(await r.alerts("digest")) == 1 and digest.sent == 1
        stored = await r.store("digest").get("last_sent")
        assert datetime.fromisoformat(stored) == digest.last_sent
        # The operator clears the bell.
        assert (await r.client.delete("/api/alerts")).status_code == 204
        assert await r.alerts("digest") == []
    async with start("digest", **env) as r:
        digest = await digest_decided(r)
        assert await r.alerts("digest") == [] and digest.sent == 0
        status = (await r.state("digest"))["status"]
        assert status["Digests sent"] == 0 and "Last sent" not in status
        # Yesterday's digest is no reason to leave out today's.
        await r.store("digest").set("last_sent", (datetime.now(UTC) - timedelta(hours=21)).isoformat())
    async with start("digest", **env) as r:
        digest = await digest_decided(r)
        assert len(await r.alerts("digest")) == 1 and digest.sent == 1
        assert datetime.fromisoformat(await r.store("digest").get("last_sent")) == digest.last_sent


async def test_daily_digest_is_not_sent_again_on_the_first_run_that_has_a_store(start: Start) -> None:
    env = digest_due_a_minute_ago()
    async with start("digest", **env) as r:
        await digest_decided(r)
        assert len(await r.alerts("digest")) == 1
        # As the version before left it: the alert, and nothing stored.
        await r.store("digest").delete("last_sent")
    async with start("digest", **env) as r:
        digest = await digest_decided(r)
        assert len(await r.alerts("digest")) == 1 and digest.sent == 0
        assert await r.store("digest").keys() == []  # nothing was sent, so nothing is stored


async def test_daily_digest_starts_whatever_its_store_holds(
    start: Start, caplog: pytest.LogCaptureFixture
) -> None:
    env = digest_due_a_minute_ago()
    async with start("digest", **env) as r:
        await digest_decided(r)
        assert len(await r.alerts("digest")) == 1
    kept: Any
    for kept in (["08:00"], {"at": "08:00"}, "this morning", 20260105, "{not JSON"):
        async with start("") as r:
            if kept == "{not JSON":
                await r.spoil("digest", "last_sent", kept)
            else:
                await r.store("digest").set("last_sent", kept)
        caplog.clear()
        # No time it can read: the alert of this morning's digest still says it was sent.
        with caplog.at_level(logging.WARNING, logger="app.plugins.digest"):
            async with start("digest", **env) as r:
                digest = await digest_decided(r)
                assert len(await r.alerts("digest")) == 1 and digest.sent == 0, kept
        said = [rec.getMessage() for rec in caplog.records if rec.name == "app.plugins.digest"]
        assert len(said) == 1 and said[0].endswith("going by the alerts"), kept

    # With that alert cleared as well nothing says it was sent: it is, and the store is in order.
    async with start("") as r:
        assert (await r.client.delete("/api/alerts")).status_code == 204
    async with start("digest", **env) as r:
        digest = await digest_decided(r)
        assert len(await r.alerts("digest")) == 1 and digest.sent == 1
        assert datetime.fromisoformat(await r.store("digest").get("last_sent")) == digest.last_sent


# ------------------------------------------------------------- unusual packets
async def unusual_ready(r: Run) -> Any:
    """The plugin, once it has read the packet log."""
    plugin = r.plugin("unusual")

    async def learned() -> bool:
        return plugin.learned is not None

    await eventually(learned)
    return plugin


async def test_unusual_packets_are_announced_once_and_learned_from_the_log(start: Start) -> None:
    long_path = "W1AW-9 asks for 7 hops (WIDE7-7); 2 is the usual limit"
    balloon = "W3BAL-11 is at 45,000 ft and moving at 35 mph: a balloon or an aircraft"
    async with start("unusual,telegram") as r:
        await unusual_ready(r)
        status = (await r.state("unusual"))["status"]
        radio = r.station.cfg.tncs[0].name
        assert status["Looking at"] == radio and status["Learned from"] == "0 packets of the last 7 days"
        await r.stub.send_path("W1AW-9", POSITION, ["WIDE7-7"])
        assert await r.until_alerts("unusual", 1) == [long_path]
        # The same from the same station is not news; something else is.
        await r.stub.send_path("W1AW-9", POSITION + " again", ["WIDE7-7"])
        await r.stub.send("W3BAL-11", POSITION[:19] + "O090/030/A=045000Up")
        assert await r.until_alerts("unusual", 2) == [long_path, balloon]

        async def posted() -> bool:
            return len(r.fake.sent) >= 2

        # In the Telegram chat the packet itself is shown below the alert.
        await eventually(posted)
        assert r.fake.sent[0]["text"] == (
            f"🧐 {long_path}\nHeard on {radio}:\nW1AW-9>APRS,WIDE7-7:{POSITION}"
        )
        status = (await r.state("unusual"))["status"]
        assert status["Alerts raised"] == 2 and status["Last"] == balloon

    # After a restart the packet log says what stations here already do.
    async with start("unusual") as r:
        plugin = await unusual_ready(r)
        assert plugin.learned == 3
        await r.stub.send_path("W1AW-9", POSITION + " once more", ["WIDE7-7"])
        await r.stub.send_path("W4XYZ", POSITION, ["RELAY", "WIDE"])
        relay = "W4XYZ uses a path that went out of use long ago (RELAY)"
        assert await r.until_alerts("unusual", 3) == [long_path, balloon, relay]
        assert (await r.state("unusual"))["status"]["Alerts raised"] == 1


async def test_unusual_packets_settings(start: Start) -> None:
    balloon = POSITION[:19] + "O090/030/A=045000Up"
    async with start("unusual", UNUSUAL_SKIP="path, busy", UNUSUAL_MAX_PER_HOUR="1") as r:
        plugin = await unusual_ready(r)
        cfg = (await r.client.get("/api/config")).json() | {"mute_calls": "W2MUTE*"}
        assert (await r.client.put("/api/config", json=cfg)).status_code == 200
        await r.stub.send_path("W1AW-9", POSITION, ["WIDE7-7"])  # a check that is left out
        await r.stub.send("W2MUTE-1", balloon)  # a muted callsign
        await r.stub.send("W3AW", balloon)
        await r.stub.send("W4AW", balloon)  # over the limit for the hour

        async def held() -> bool:
            return bool(plugin.held)

        await eventually(held)
        assert await r.alerts("unusual") == [
            "W3AW is at 45,000 ft and moving at 35 mph: a balloon or an aircraft"
        ]
        status = (await r.state("unusual"))["status"]
        assert status["Checks"] == "broken, type, jump, far, flying"
        assert status["Held back (over 1 an hour)"] == 1 and status["Alerts raised"] == 1

    async with start("unusual", UNUSUAL_SKIP="paths") as r:
        assert (await r.state("unusual"))["error"].startswith("UNUSUAL_SKIP: there is no check called paths")
    async with start("unusual", UNUSUAL_SKIP="", UNUSUAL_DAYS="a week") as r:
        assert (await r.state("unusual"))["error"].startswith("UNUSUAL_DAYS, UNUSUAL_ALTITUDE_FT")


BALLOON = POSITION[:19] + "O090/030/A=045000Up"


def flying(call: str) -> str:
    return f"{call} is at 45,000 ft and moving at 35 mph: a balloon or an aircraft"


def seven_hops(call: str) -> str:
    return f"{call} asks for 7 hops (WIDE7-7); 2 is the usual limit"


async def unusual_stored(r: Run, count: int) -> list[datetime]:
    """When the plugin raised the alerts of the last hour, as the database has it, once it
    holds that many."""
    kept: list[str] = []

    async def enough() -> bool:
        kept[:] = await r.store("unusual").get("alert_times") or []
        return len(kept) == count

    await eventually(enough)
    return [datetime.fromisoformat(t) for t in kept]


async def unusual_held(r: Run, plugin: Any, count: int) -> None:
    """Wait until the plugin has held that many alerts back."""
    await eventually(lambda: _is(plugin.held == count))


async def test_unusual_packets_keep_to_the_hourly_limit_across_a_restart(start: Start) -> None:
    env = {"UNUSUAL_MAX_PER_HOUR": "2"}
    async with start("unusual", **env) as r:
        plugin = await unusual_ready(r)
        assert await r.store("unusual").keys() == []  # nothing to keep yet
        await r.stub.send("W3AW", BALLOON)
        assert await r.until_alerts("unusual", 1) == [flying("W3AW")]
        first = await unusual_stored(r, 1)
        assert first == list(plugin.times) and first[0].utcoffset() == timedelta(0)

    # One of the hour's two is used up: one more is announced, the next is held back.
    async with start("unusual", **env) as r:
        plugin = await unusual_ready(r)
        assert list(plugin.times) == first
        status = (await r.state("unusual"))["status"]
        assert status["Alerts raised"] == 0 and not [k for k in status if k.startswith("Held back")]
        await r.stub.send("W4AW", BALLOON)
        assert await r.until_alerts("unusual", 2) == [flying("W3AW"), flying("W4AW")]
        await r.stub.send("W5AW", BALLOON)
        await unusual_held(r, plugin, 1)
        status = (await r.state("unusual"))["status"]
        assert status["Held back (over 2 an hour)"] == 1 and status["Alerts raised"] == 1
        both = await unusual_stored(r, 2)
        assert both == list(plugin.times) and both[0] == first[0]

    # Nothing is left of the hour, whoever sends what.
    async with start("unusual", **env) as r:
        plugin = await unusual_ready(r)
        assert list(plugin.times) == both
        await r.stub.send("W6AW", BALLOON)
        await r.stub.send_path("W6AW", POSITION, ["WIDE7-7"])
        await unusual_held(r, plugin, 2)
        assert await r.alerts("unusual") == [flying("W3AW"), flying("W4AW")]
        assert await unusual_stored(r, 2) == both  # what is held back takes nothing from the hour

    # The app is stopped until the first of the two is over an hour old: there is room for one.
    async with start("") as r:
        now = datetime.now(UTC)
        aged = [now - timedelta(minutes=61), now - timedelta(minutes=30)]
        await r.store("unusual").set("alert_times", [t.isoformat() for t in aged])
    async with start("unusual", **env) as r:
        plugin = await unusual_ready(r)
        assert list(plugin.times) == aged[1:]
        assert await unusual_stored(r, 1) == aged[1:]  # the old one is dropped from the store too
        await r.stub.send("W7AW", BALLOON)
        assert (await r.until_alerts("unusual", 3))[2] == flying("W7AW")
        await r.stub.send("W8AW", BALLOON)
        await unusual_held(r, plugin, 1)
        assert len(await r.alerts("unusual")) == 3
        kept = await unusual_stored(r, 2)
        assert kept == list(plugin.times) and kept[0] == aged[1]

    # With a higher limit the same stored times leave more room.
    async with start("unusual", UNUSUAL_MAX_PER_HOUR="3") as r:
        plugin = await unusual_ready(r)
        assert list(plugin.times) == kept
        await r.stub.send("W9AW", BALLOON)
        assert (await r.until_alerts("unusual", 4))[3] == flying("W9AW")
        await r.stub.send("W0AW", BALLOON)
        await unusual_held(r, plugin, 1)


async def test_unusual_packets_start_whatever_their_store_holds(
    start: Start, caplog: pytest.LogCaptureFixture
) -> None:
    def said() -> list[str]:
        return [rec.getMessage() for rec in caplog.records if rec.name == "app.plugins.unusual"]

    kept: Any
    for kept in ({"W3AW": "12:00"}, "an hour ago", 7, "{not JSON"):
        async with start("") as r:
            if kept == "{not JSON":
                await r.spoil("unusual", "alert_times", kept)
            else:
                await r.store("unusual").set("alert_times", kept)
        caplog.clear()
        # Nothing it can read: it starts with the whole hour free, and the store is put in order.
        with caplog.at_level(logging.WARNING, logger="app.plugins.unusual"):
            async with start("unusual", UNUSUAL_MAX_PER_HOUR="1") as r:
                plugin = await unusual_ready(r)
                assert list(plugin.times) == [], kept
                assert await r.store("unusual").get("alert_times") == [], kept
        assert len(said()) == 1 and said()[0].endswith("starting without it"), kept

    # A number is not a time, though it could be read as a date.
    async with start("") as r:
        await r.store("unusual").set("alert_times", [20260105])
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.plugins.unusual"):
        async with start("unusual") as r:
            assert list((await unusual_ready(r)).times) == []
    assert len(said()) == 1 and said()[0].endswith("they are left out")

    # In a list, what is no time is left out, as is a time over an hour old and one that is yet
    # to come (the clock was set back); the others count, in the order of the clock.
    now = datetime.now(UTC)
    recent, earlier = now - timedelta(minutes=20), now - timedelta(minutes=40)
    mixed = [
        recent.isoformat(),
        "last Tuesday",
        None,
        [recent.isoformat()],
        (now - timedelta(hours=2)).isoformat(),
        (now + timedelta(hours=3)).isoformat(),
        earlier.replace(tzinfo=None).isoformat(),  # no time zone: UTC
    ]
    async with start("") as r:
        await r.store("unusual").set("alert_times", mixed)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.plugins.unusual"):
        async with start("unusual", UNUSUAL_MAX_PER_HOUR="3") as r:
            plugin = await unusual_ready(r)
            assert list(plugin.times) == [earlier, recent]
            assert await unusual_stored(r, 2) == [earlier, recent]
            await r.stub.send("W3AW", BALLOON)
            assert await r.until_alerts("unusual", 1) == [flying("W3AW")]
            await r.stub.send("W4AW", BALLOON)
            await unusual_held(r, plugin, 1)
            assert (await unusual_stored(r, 3))[:2] == [earlier, recent]
    assert len(said()) == 1 and said()[0].endswith("they are left out")

    # A list in order says nothing at all.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.plugins.unusual"):
        async with start("unusual", UNUSUAL_MAX_PER_HOUR="3") as r:
            assert len((await unusual_ready(r)).times) == 3
    assert said() == []


async def test_unusual_packets_go_on_when_the_store_fails(
    start: Start, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise OSError("the disk is full")

    with caplog.at_level(logging.WARNING, logger="app.plugins.unusual"):
        async with start("unusual", UNUSUAL_MAX_PER_HOUR="1") as r:
            plugin = await unusual_ready(r)
            with monkeypatch.context() as patched:
                patched.setattr(PluginStore, "set", broken)
                await r.stub.send("W3AW", BALLOON)
                assert await r.until_alerts("unusual", 1) == [flying("W3AW")]
                await eventually(lambda: _is(plugin.raised == 1 and plugin.last == flying("W3AW")))
                # The limit holds for as long as the app runs, stored or not.
                await r.stub.send("W4AW", BALLOON)
                await unusual_held(r, plugin, 1)
            assert await r.store("unusual").keys() == []
        said = [rec.getMessage() for rec in caplog.records if rec.name == "app.plugins.unusual"]
        assert said == ["Could not save when the last alerts were raised"]

        # Nor does a store that cannot be read keep the plugin from starting.
        caplog.clear()
        with monkeypatch.context() as patched:
            patched.setattr(PluginStore, "get", broken)
            patched.setattr(PluginStore, "set", broken)
            async with start("unusual", UNUSUAL_MAX_PER_HOUR="1") as r:
                plugin = await unusual_ready(r)
                assert list(plugin.times) == []
                await r.stub.send("W5AW", BALLOON)
                assert (await r.until_alerts("unusual", 2))[1] == flying("W5AW")
        said = [rec.getMessage() for rec in caplog.records if rec.name == "app.plugins.unusual"]
        assert said[0] == "Could not read when the last alerts were raised; starting without it"


async def test_unusual_packets_learn_from_what_they_would_have_looked_at(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.plugins.unusual.UnusualPlugin.CHUNK", 100)  # several chunks of the log
    now = datetime.now(UTC)
    async with start("") as r:
        # APRS-IS comes first in the settings and is switched on; nothing listens where it points.
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            port = unused.getsockname()[1]
        radio = r.conn
        cfg = (await r.client.get("/api/config")).json()
        internet = {"id": "is1", "kind": "aprsis", "name": "APRS-IS", "host": "127.0.0.1", "port": port}
        cfg |= {"tncs": [internet, cfg["tncs"][0]], "beacon_enabled": False}
        assert (await r.client.put("/api/config", json=cfg)).status_code == 200
        await r.log(now - timedelta(hours=3), "W1AW-9", "WIDE7-7", via=radio, count=250)
        await r.log(now - timedelta(days=8), "W2OLD", "WIDE7-7", via=radio)  # too long ago to count
        await r.log(now - timedelta(hours=2), "W3NET", "WIDE7-7,qAR,W3IGT", via="is1")
        await r.log(now - timedelta(hours=3), "W8JMP", via=radio)
        async with r.station.sm() as s:
            for call, direction, duplicate in (("W4DUP", "rx", True), ("W5SENT", "tx", False)):
                s.add(
                    Packet(
                        ts=now - timedelta(hours=1),
                        direction=direction,
                        source=call,
                        dest="APRS",
                        path="WIDE7-7",
                        info=POSITION,
                        ptype="position",
                        tnc="TNC",
                        via=radio,
                        duplicate=duplicate,
                    )
                )
            await s.commit()

    # Radios only: what the radio heard in the last days, each packet once, is nothing new.
    others = ["W2OLD", "W3NET", "W4DUP", "W5SENT"]
    repeated = ["A1AA-1*", "B1BB-1*", "C1CC-1*", "D1DD-1*", "E1EE-1*"]
    async with start("unusual") as r:
        plugin = await unusual_ready(r)
        assert plugin.learned == 251 and plugin.detector.packets == 251
        status = (await r.state("unusual"))["status"]
        assert status["Looking at"] == "TNC"
        assert status["Learned from"] == "251 packets of the last 7 days"
        # Three hours after it was last heard a station may well be 138 miles on: no jump.
        await r.stub.send_path("W8JMP", "!4207.40N/07525.93W-Test", [])
        for call in ("W1AW-9", *others):
            await r.stub.send_path(call, POSITION, ["WIDE7-7"])
        assert await r.until_alerts("unusual", 4) == [seven_hops(call) for call in others]
        # What comes from APRS-IS is not looked at.
        await r.station.handle_packet("W6NET", "APRS", ["WIDE7-7", "qAR", "W3IGT"], POSITION, "is1")
        await r.station.handle_packet("W7NET", "APRS", [*repeated, "qAR", "W3IGT"], POSITION, "is1")

    # With APRS-IS as well: its packets in the log are learned too, and what it brings is looked at.
    async with start("unusual", UNUSUAL_APRSIS="true", UNUSUAL_MAX_PER_HOUR="10") as r:
        plugin = await unusual_ready(r)
        assert plugin.learned == 251 + 6 + 3  # those, the six sent since, and three from APRS-IS
        status = (await r.state("unusual"))["status"]
        assert status["Looking at"] == "TNC, APRS-IS"  # the radios first
        assert status["Learned from"] == "260 packets of the last 7 days"
        # Known from the log; and how often a packet was repeated is counted for a radio only,
        # in the log as well.
        await r.station.handle_packet("W6NET", "APRS", ["WIDE7-7", "qAR", "W3IGT"], POSITION, "is1")
        await r.station.handle_packet("W7NET", "APRS", [*repeated, "qAR", "W3IGT"], POSITION, "is1")
        await r.station.handle_packet("W8NET", "APRS", ["WIDE7-7", "qAR", "W3IGT"], POSITION, "is1")
        await r.stub.send_path("W7NET", POSITION + " on the air", repeated)
        assert (await r.until_alerts("unusual", 6))[4:] == [
            seven_hops("W8NET"),
            "W7NET was repeated 5 times before it got here (A1AA-1, B1BB-1, C1CC-1, D1DD-1, E1EE-1)",
        ]
        # Switched off in Settings, APRS-IS is no longer looked at.
        cfg = (await r.client.get("/api/config")).json()
        cfg["tncs"][0]["enabled"] = False
        assert (await r.client.put("/api/config", json=cfg)).status_code == 200
        assert (await r.state("unusual"))["status"]["Looking at"] == "TNC"


async def test_unusual_packets_measure_from_where_the_station_is(start: Start) -> None:
    def north(lat: str) -> str:
        """A position report at this latitude, on the meridian the station will be on."""
        return f"!{lat}/07500.00W-"

    async with start("unusual") as r:
        plugin = await unusual_ready(r)

        async def looked_at(count: int) -> dict[str, Any]:
            await eventually(lambda: _is(plugin.detector.packets == count))
            return dict((await r.state("unusual"))["status"])

        # The station has no position of its own: there is no telling how far anything is.
        await r.stub.send_path("W1AW", north("4030.00N"), [])
        assert "Farthest heard directly" not in await looked_at(1)
        # It is given one in Settings while the app runs.
        cfg = (await r.client.get("/api/config")).json()
        cfg |= {"beacon_lat": 40.0, "beacon_lon": -75.0, "beacon_enabled": False}
        assert (await r.client.put("/api/config", json=cfg)).status_code == 200
        await r.stub.send_path("W2AW", north("4035.00N"), [])
        assert (await looked_at(2))["Farthest heard directly"] == "W2AW, 40 mi"
        await r.stub.send_path("W6AW", north("4300.00N"), ["W3DIGI-1*", "WIDE2-1"])  # not directly
        await r.stub.send_path("W3AW", north("4100.00N"), [])
        assert await r.until_alerts("unusual", 1) == [
            "W3AW was heard directly from 69 mi away, farther than any other station in the last 7 days "
            "(W2AW at 40 mi)"
        ]
        assert (await looked_at(4))["Farthest heard directly"] == "W3AW, 69 mi"

    # Read from the packet log, those heard directly are measured from where the station is now.
    async with start("unusual", UNUSUAL_UNITS="km") as r:
        plugin = await unusual_ready(r)
        assert plugin.learned == 4
        assert (await r.state("unusual"))["status"]["Farthest heard directly"] == "W3AW, 111 km"
        measured = {call for day in plugin.detector.far_by_day.values() for call in day}
        assert measured == {"W1AW", "W2AW", "W3AW"}
        await r.stub.send_path("W4AW", north("4200.00N"), [])
        assert (await r.until_alerts("unusual", 2))[1] == (
            "W4AW was heard directly from 222 km away, farther than any other station in the last 7 days "
            "(W3AW at 111 km)"
        )
