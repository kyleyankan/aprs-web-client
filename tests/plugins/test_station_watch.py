"""The plugins that watch the station itself: digipeater watch, noise and coverage watch, the
daily digest, and unusual packets (what counts as unusual is in test_unusual.py)."""

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.core.config import Settings
from app.main import create_app
from app.models import Alert, HeardStation, Message, Packet, Station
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


# ---------------------------------------------------------------- daily digest
async def test_daily_digest(start: Start) -> None:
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
