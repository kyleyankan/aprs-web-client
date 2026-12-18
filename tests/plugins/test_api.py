"""What a plugin reads and does through ``self.ctx`` (plugin API 2), against the whole app on a
database of its own.  The store by itself is in test_store.py, the helpers in test_helpers.py."""

import asyncio
import fnmatch
import logging
import random
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, func, insert, select

from app.api import schemas
from app.models import Alert, HeardStation, Message, Packet, PluginData, Station
from app.plugins import (
    AprsError,
    Connection,
    ConnectionCount,
    HeardEntry,
    HeardSummary,
    LoggedPacket,
    LogRange,
    MessageCounts,
    PacketCounts,
    PluginContext,
    PluginStore,
    TxDisabled,
    _queries,
    digiwatch,
    telegram,
)
from app.services import heard
from app.services.station import AprsStation
from tests.api.test_integration import IsStub, TncStub, eventually
from tests.plugins import test_station_watch as station_watch
from tests.plugins.test_station_watch import POSITION, Run, Start

# The fixture that runs the whole app: start("digiwatch", DIGIWATCH_...=value).
start = station_watch.start

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
ZERO = timedelta(0)


def context(r: Run, name: str = "demo") -> PluginContext:
    """What a plugin of that name would be handed as ``self.ctx``."""
    return PluginContext(name, r.station, {})


def whole_second() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def packet(
    when: datetime,
    source: str,
    path: str = "",
    via: str | None = "tnc1",
    *,
    direction: str = "rx",
    duplicate: bool = False,
) -> Packet:
    return Packet(
        ts=when,
        direction=direction,
        source=source,
        dest="APRS",
        path=path,
        info=POSITION,
        ptype="position",
        tnc="TNC",
        via=via,
        duplicate=duplicate,
    )


def message(when: datetime, direction: str, other: str, status: str = "", **more: Any) -> Message:
    """A message to (direction "out") or from another station."""
    out = direction == "out"
    fields: dict[str, Any] = {
        "ts": when,
        "direction": direction,
        "source": "N0TEST-5" if out else other,
        "addressee": other if out else "N0TEST-5",
        "peer": other,
        "text": "Hello",
        "status": status or ("acked" if out else "received"),
        "read": True,
    }
    return Message(**fields | more)


async def add(r: Run, *rows: Any) -> None:
    async with r.station.sm() as s:
        s.add_all(rows)
        await s.commit()


async def save(r: Run, **changes: Any) -> None:
    """Change settings as the Settings page does."""
    cfg = (await r.client.get("/api/config")).json()
    answer = await r.client.put("/api/config", json=cfg | changes)
    assert answer.status_code == 200, answer.text


async def switch_tx(r: Run, on: bool) -> None:
    assert (await r.client.post("/api/tx", json={"enabled": on})).status_code == 200


def unused_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def statements(r: Run) -> Iterator[list[str]]:
    """The SQL the app sends to the database meanwhile."""
    seen: list[str] = []
    engine = r.station.sm.kw["bind"].sync_engine

    def note(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", note)


# ----------------------------------------------------------- your station now
async def test_connections_and_radios_tell_what_is_set_up_and_how_it_is_doing(start: Start) -> None:
    async with start("") as r:
        ctx = context(r)
        client = r.station.tncs[r.conn]
        assert client.connected_since is not None
        [radio] = ctx.connections()
        assert radio == Connection(
            id="tnc1",
            name="TNC",
            radio=True,
            enabled=True,
            connected=True,
            connected_since=datetime.fromtimestamp(client.connected_since, UTC),
            warning=None,
        )
        assert radio.connected_since is not None and radio.connected_since.utcoffset() == ZERO
        assert abs(datetime.now(UTC) - radio.connected_since) < timedelta(minutes=1)
        client.connected_since = time.time() - 4 * 3600  # it follows the connection itself
        since = ctx.connections()[0].connected_since
        assert since is not None and abs(datetime.now(UTC) - since - 4 * HOUR) < timedelta(minutes=1)
        assert ctx.radios() == {"tnc1": "TNC"}

        # APRS-IS is a connection but not a radio; a radio that is switched off is not one to count on.
        is_stub = IsStub()
        server = await asyncio.start_server(is_stub.handle, "127.0.0.1", 0)
        internet = {
            "id": "is1",
            "kind": "aprsis",
            "name": "APRS-IS",
            "host": "127.0.0.1",
            "port": server.sockets[0].getsockname()[1],
            "passcode": "12345",
            "filter": "r/40/-75/50",
        }
        spare = {"id": "spare", "name": "Spare radio", "host": "127.0.0.1", "port": 9, "enabled": False}
        cfg = (await r.client.get("/api/config")).json()
        await save(r, tncs=[cfg["tncs"][0], internet, spare])
        await asyncio.wait_for(is_stub.ready.wait(), 5)

        async def online() -> bool:
            return bool(r.station.tncs["is1"].connected)

        await eventually(online)
        got = {c.id: c for c in ctx.connections()}  # the same ctx: the settings are read afresh
        assert list(got) == ["tnc1", "is1", "spare"]
        assert (got["is1"].name, got["is1"].radio, got["is1"].enabled) == ("APRS-IS", False, True)
        assert got["is1"].connected and got["is1"].connected_since is not None
        assert got["spare"] == Connection("spare", "Spare radio", True, False, False, None, None)
        assert ctx.radios() == {"tnc1": "TNC"}
        shown = repr(ctx.connections())
        for private in ("12345", "passcode", "127.0.0.1", "host", "r/40", "filter"):
            assert private not in shown

        # The app's own warnings: by connection, and all of them as texts.
        quiet = "TNC has heard nothing for 3 hours, where 40 packets are usual."
        unheard = "Nobody repeats you: 8 packets sent, none heard back."
        r.station.health = [
            {"kind": "quiet", "conn": "tnc1", "name": "TNC", "text": quiet, "since": "2026-01-05T12:00:00"},
            {
                "kind": "unheard",
                "conn": "",
                "name": "N0TEST-5",
                "text": unheard,
                "since": "2026-01-05T12:00:00",
            },
        ]
        assert {c.id: c.warning for c in ctx.connections()} == {"tnc1": quiet, "is1": None, "spare": None}
        told = ctx.warnings()
        assert told == [quiet, unheard]
        told.clear()  # a copy: the app's own list is not the plugin's to change
        assert len(r.station.health) == 2 and ctx.warnings() == [quiet, unheard]
        r.station.health = []
        assert ctx.warnings() == [] and ctx.connections()[0].warning is None
        server.close()


async def test_position_lists_and_transmit_state_follow_the_settings(start: Start) -> None:
    async with start("") as r:
        ctx = context(r)
        assert ctx.mycall == "N0TEST-5"
        assert ctx.my_position() is None
        await save(r, beacon_lat=40.0, beacon_lon=-75.5)
        assert ctx.my_position() == (40.0, -75.5)  # no restart, the same ctx

        assert (ctx.watch_calls(), ctx.mute_calls(), ctx.block_calls()) == ([], [], [])
        await save(r, watch_calls="w1aw*\n\nn0test-9", mute_calls="W2MUTE*", block_calls="w3bad, W3WORSE-1")
        assert ctx.watch_calls() == ["W1AW*", "N0TEST-9"]
        assert ctx.mute_calls() == ["W2MUTE*"]
        assert ctx.block_calls() == ["W3BAD", "W3WORSE-1"]
        await ctx.set_quiet("w4loud", "mute")
        await ctx.set_quiet("W3BAD", "none")
        assert ctx.mute_calls() == ["W2MUTE*", "W4LOUD"] and ctx.block_calls() == ["W3WORSE-1"]
        ctx.watch_calls().append("W9NOT")  # a new list every time
        assert ctx.watch_calls() == ["W1AW*", "N0TEST-9"]

        assert ctx.transmit_state() == "on"
        await switch_tx(r, False)
        assert ctx.transmit_state() == "paused"
        await switch_tx(r, True)
        assert ctx.transmit_state() == "on"
        await save(r, mycall="N0CALL")  # no callsign set, the switch still on
        assert ctx.transmit_state() == "off" and ctx.mycall == "N0CALL"
        await switch_tx(r, False)  # both: the operator's switch is what is said
        assert ctx.transmit_state() == "paused"


async def test_the_station_itself_is_still_handed_out(start: Start, caplog: pytest.LogCaptureFixture) -> None:
    """Plugins written before API 2 reach into the app through ctx.station.  It still works; the
    first time is said once, and the context remembers it for the Plugins page."""

    def said() -> list[str]:
        return [rec.getMessage() for rec in caplog.records if rec.name.startswith("app.plugins")]

    async with start("") as r:
        ctx = context(r)
        with caplog.at_level(logging.WARNING, logger="app.plugins"):
            # The API itself says nothing and marks nothing.
            assert isinstance(ctx.store, PluginStore) and ctx.mycall == "N0TEST-5"
            assert ctx.radios() == {"tnc1": "TNC"} and await ctx.find_stations() == []
            assert said() == [] and ctx.internals_used is False
            assert ctx.station is r.station
            assert ctx.internals_used is True
            assert ctx.station.cfg.mycall == "N0TEST-5"
            assert ctx.station.sm is r.station.sm
        assert said() == [
            "Plugin demo uses ctx.station, the app's internals; an update can break it. See docs/plugins.md"
        ]
        assert caplog.records[-1].levelno == logging.WARNING
        with pytest.raises(AttributeError):  # it is handed out, not set
            ctx.station = None
        assert context(r).internals_used is False  # each plugin's own context keeps its own count


# ------------------------------------------------------------- heard_between
async def test_heard_between_is_what_one_connection_received_from_others(start: Start) -> None:
    async with start("") as r:
        ctx = context(r)
        now = whole_second()
        begin, end, mid = now - 3 * HOUR, now - HOUR, now - 2 * HOUR
        assert await ctx.heard_between("tnc1", begin, end) == HeardSummary(0, frozenset(), frozenset())

        await r.log(mid, "W3DIRECT", count=3)
        await r.log(mid, "w3lower")  # callsigns come out in capitals
        await r.log(mid, "W3ASKS", path="WIDE1-1,WIDE2-1")  # a path asked for, not used
        await r.log(mid, "W3RELAY", path="W3DIGI-1*,WIDE2-1", count=2)
        await r.log(mid, "W3ALIAS", path="WIDE1-1*")  # passed on by a digipeater that gave no name
        await r.log(mid, "W3BOTH", path="W3DIGI-1*,WIDE2*")
        await r.log(mid, "W3BOTH")  # also straight from it
        await r.log(mid, "W3SELF", path="W3SELF*,WIDE2-1")  # its own callsign as the last hop used
        await r.log(begin, "W3FIRST")  # the start is inside
        await r.log(begin - timedelta(seconds=1), "W3EARLY")
        await r.log(end, "W3LATE")  # the end is not
        await r.log(mid, "n0TeSt-5", count=4)  # this station's own, however it is written
        await r.log(mid, "K9NET", path="TCPIP*,qAC,T2TEST", via="is1", count=5)  # another connection
        await add(r, packet(mid, "W3SENT", direction="tx"))  # sent through the same radio

        got = await ctx.heard_between("tnc1", begin, end)
        assert got.packets == 3 + 1 + 1 + 2 + 1 + 2 + 1 + 1
        assert got.stations == {
            "W3DIRECT",
            "W3LOWER",
            "W3ASKS",
            "W3RELAY",
            "W3ALIAS",
            "W3BOTH",
            "W3SELF",
            "W3FIRST",
        }
        assert got.direct == {"W3DIRECT", "W3LOWER", "W3ASKS", "W3BOTH", "W3FIRST"}
        assert isinstance(got.stations, frozenset) and isinstance(got.direct, frozenset)
        # Times without a zone are UTC, as everywhere in the app.
        assert await ctx.heard_between("tnc1", begin.replace(tzinfo=None), end.replace(tzinfo=None)) == got

        # No end: up to now.
        to_now = await ctx.heard_between("tnc1", begin)
        assert to_now.packets == got.packets + 1 and to_now.stations == got.stations | {"W3LATE"}

        internet = await ctx.heard_between("is1", begin, end)
        assert internet == HeardSummary(5, frozenset({"K9NET"}), frozenset())
        assert await ctx.heard_between("nothing", begin, end) == HeardSummary(0, frozenset(), frozenset())

        # At most a week at a time.
        assert (await ctx.heard_between("tnc1", now - 7 * DAY, now)).packets == got.packets + 2
        with pytest.raises(ValueError, match="at most 7 days"):
            await ctx.heard_between("tnc1", now - 8 * DAY, now)
        with pytest.raises(ValueError, match="at most 7 days"):
            await ctx.heard_between("tnc1", now - 7 * DAY - HOUR)
        # "The last 7 days" is not refused for the moment that passes before it is looked at.
        last_week = await ctx.heard_between("tnc1", datetime.now(UTC) - 7 * DAY)
        assert last_week.packets == got.packets + 2
        with pytest.raises(ValueError, match="at most 7 days"):
            await ctx.heard_between("tnc1", now - 7 * DAY - timedelta(minutes=2), now)
        with pytest.raises(ValueError, match="at most 7 days"):
            await ctx.heard_between("tnc1", datetime.now(UTC) - 7 * DAY - timedelta(minutes=2))


async def row_by_row(r: Run, conn: str, begin: datetime, end: datetime) -> tuple[int, set[str], set[str]]:
    """What the built-in plugins ran before the API had heard_between (in a module of their own,
    now gone): every row of the stretch, its path read one packet at a time.  Gives the
    packets, the stations and those heard directly."""
    packets, stations, direct = 0, set[str](), set[str]()
    q = select(Packet.source, Packet.path).where(
        Packet.direction == "rx",
        Packet.via == conn,
        Packet.ts >= begin,
        Packet.ts < end,
        Packet.source != r.station.mycall,
    )
    async with r.station.sm() as s:
        for source, path in (await s.execute(q)).all():
            call = source.upper()
            packets += 1
            stations.add(call)
            route = heard.route(source, path)
            if route.radio and route.last == call:
                direct.add(call)
    return packets, stations, direct


async def test_heard_between_agrees_with_what_the_plugins_ran_before(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same rows read the way the built-in plugins read them before the API had this call."""
    rng = random.Random(7)
    calls = [f"W3ST{i}" for i in range(25)] + ["w3low-1", "K1abc-9"]
    paths = [
        "",
        "",
        "WIDE1-1,WIDE2-1",
        "W3DIGI-1*,WIDE2-1",
        "W3DIGI-1,WIDE1*",
        "W3DIGI-1,WIDE1*,W3DIGI-2*,WIDE2*",
        "WIDE1-1*",
        "WIDE1*,WIDE2-1",
        "TCPIP*,qAC,T2TEST",
        "WIDE1-1,qAR,W3GATE-10",
        "W3DIGI-1*,WIDE2-1,qAR,W3GATE-10",
        "qAO,W3GATE-10",
        "qAS,W3GATE-10",
    ]
    async with start("") as r:
        ctx = context(r)
        now = whole_second()
        rows = [
            packet(
                now - timedelta(minutes=rng.randrange(1, 300), seconds=rng.randrange(60)),
                rng.choice(calls),
                rng.choice(paths),
                rng.choice(("tnc1", "tnc1", "is1")),
            )
            for _ in range(400)
        ]
        await add(r, *rows, packet(now - HOUR, "N0TEST-5"), packet(now - HOUR, "N0TEST-5", via="is1"))

        async def compare() -> int:
            packets = 0
            for conn in ("tnc1", "is1"):
                for back, length in ((300, 300), (240, 120), (60, 45), (10, 10)):
                    begin = now - timedelta(minutes=back)
                    end = begin + timedelta(minutes=length)
                    old = await row_by_row(r, conn, begin, end)
                    new = await ctx.heard_between(conn, begin, end)
                    assert (new.packets, new.stations, new.direct) == old
                    assert new.direct <= new.stations
                    packets += new.packets
            return packets

        assert await compare() > 400
        # Many different paths are added up in a thread: the answer is the same.
        monkeypatch.setattr(_queries, "THREAD_ABOVE", 0)
        assert await compare() > 400

        # The one place the two differ, on purpose: a sender whose own callsign is the last hop
        # used was relayed, so it is no longer counted as heard directly.
        await r.log(now - 5 * HOUR - timedelta(minutes=30), "W3SELF", path="W3SELF*,WIDE2-1")
        begin, end = now - 6 * HOUR, now - 5 * HOUR
        new = await ctx.heard_between("tnc1", begin, end)
        assert await row_by_row(r, "tnc1", begin, end) == (1, {"W3SELF"}, {"W3SELF"})
        assert new == HeardSummary(1, frozenset({"W3SELF"}), frozenset())


# ------------------------------------------------------------- the packet log
async def test_log_range_is_the_first_and_last_time_not_the_first_and_last_row(start: Start) -> None:
    async with start("") as r:
        ctx = context(r)
        assert await ctx.log_range() == LogRange(None, None)
        assert await ctx.log_range(["tnc1"]) == LogRange(None, None)
        now = whole_second()
        await r.log(now - DAY, "W3ST1")
        await r.log(now - HOUR, "W3ST1")
        await r.log(now - 2 * DAY, "K9NET", via="is1")
        await r.log(now - 3 * DAY, "W3ST0")  # where the radio's log begins, put in last
        # What this station sent through the radio is not something it received.
        await add(
            r, packet(now - 5 * DAY, "N0TEST-5", direction="tx"), packet(now, "N0TEST-5", direction="tx")
        )

        whole = await ctx.log_range()
        assert whole == LogRange(oldest=now - 3 * DAY, newest=now - HOUR)
        assert whole.oldest is not None and whole.oldest.utcoffset() == ZERO
        assert whole.newest is not None and whole.newest.utcoffset() == ZERO
        assert await ctx.log_range(["tnc1"]) == whole
        assert await ctx.log_range(["is1"]) == LogRange(now - 2 * DAY, now - 2 * DAY)
        assert await ctx.log_range("is1") == LogRange(now - 2 * DAY, now - 2 * DAY)  # one id as text
        assert await ctx.log_range(["is1", "tnc1"]) == whole
        assert await ctx.log_range({"tnc1": "TNC"}) == whole  # what ctx.radios() gives
        assert await ctx.log_range([]) == LogRange(None, None)
        assert await ctx.log_range(["nothing"]) == LogRange(None, None)


async def test_packet_counts_for_a_report(start: Start) -> None:
    async with start("") as r:
        ctx = context(r)
        # A second connection, set up after the first: the operator's order is not the alphabet's.
        cfg = (await r.client.get("/api/config")).json()
        spare = {"id": "a2", "name": "Second", "host": "127.0.0.1", "port": 9, "enabled": False}
        await save(r, tncs=[cfg["tncs"][0], spare])
        now = whole_second()
        since, mid = now - DAY, now - 2 * HOUR
        assert await ctx.packet_counts(since, now) == PacketCounts(0, 0, 0, {})

        await r.log(mid, "W3ST1", count=3)
        await r.log(mid, "W3ST2", count=2)
        await add(r, packet(mid, "W3ST1", via="a2", duplicate=True))  # the same packet on the other radio
        await r.log(mid, "W3ST3", via="a2")
        await r.log(mid, "K9NET", path="TCPIP*,qAC,T2TEST", via="is1", count=4)  # no longer set up
        await add(r, packet(mid, "W3ST4", via=None))  # logged before connections were recorded
        await r.log(mid, "N0TEST-5", count=2)  # this station's own
        await r.log(mid, "n0test-5")
        await add(r, *[packet(mid + timedelta(minutes=i), "N0TEST-5", direction="tx") for i in range(3)])
        await add(r, packet(since - HOUR, "N0TEST-5", direction="tx"))
        await r.log(since - 2 * HOUR, "W3OLD", count=5)  # the day before
        await r.log(since, "W3EDGE")  # the start is inside
        await r.log(now, "W3LATE")  # the end is not

        got = await ctx.packet_counts(since, now)
        assert got == PacketCounts(
            packets=13,
            stations=6,
            sent=3,
            by_connection={
                "tnc1": ConnectionCount(packets=6, stations=3),
                "a2": ConnectionCount(packets=2, stations=2),
                "": ConnectionCount(packets=1, stations=1),
                "is1": ConnectionCount(packets=4, stations=1),
            },
        )
        assert list(got.by_connection) == ["tnc1", "a2", "", "is1"]
        assert got.packets == sum(c.packets for c in got.by_connection.values())
        # The day before is the same call with the earlier stretch.
        before = await ctx.packet_counts(since - DAY, since)
        assert (before.packets, before.stations, before.sent) == (5, 1, 1)
        assert before.by_connection == {"tnc1": ConnectionCount(5, 1)}
        # No end: up to now.
        assert (await ctx.packet_counts(since)).packets == 14

        with pytest.raises(ValueError, match="at most 7 days"):
            await ctx.packet_counts(now - 8 * DAY, now)
        assert (await ctx.packet_counts(now - 7 * DAY, now)).packets == 18
        # "The last 7 days" is not refused for the moment that passes before it is looked at.
        assert (await ctx.packet_counts(datetime.now(UTC) - 7 * DAY)).packets == 19
        with pytest.raises(ValueError, match="at most 7 days"):
            await ctx.packet_counts(now - 7 * DAY - timedelta(minutes=2), now)
        with pytest.raises(ValueError, match="at most 7 days"):
            await ctx.packet_counts(datetime.now(UTC) - 7 * DAY - timedelta(minutes=2))


async def collect(ctx: PluginContext, since: datetime, **how: Any) -> list[list[LoggedPacket]]:
    return [batch async for batch in ctx.packet_log(since, **how)]


def plain_rows(count: int, first: datetime, name: str = "W3S") -> list[dict[str, Any]]:
    return [
        {
            "ts": first + timedelta(seconds=i),
            "direction": "rx",
            "source": f"{name}{i % 50}",
            "dest": "APRS",
            "path": "",
            "info": POSITION,
            "ptype": "position",
            "via": "tnc1",
            "duplicate": False,
        }
        for i in range(count)
    ]


async def test_packet_log_hands_out_the_received_packets_a_chunk_at_a_time(start: Start) -> None:
    async with start("") as r:
        ctx = context(r)
        now = whole_second()
        since = now - 2 * HOUR
        assert await collect(ctx, since) == []
        async with r.station.sm() as s:
            await s.execute(insert(Packet), plain_rows(2500, since))
            await s.commit()
        await add(
            r,
            *[packet(since + HOUR, "W3DUP", via="tnc1", duplicate=True) for _ in range(3)],
            *[packet(since + HOUR, "N0TEST-5", direction="tx") for _ in range(2)],
            *[packet(since + HOUR, "K9NET", "TCPIP*,qAC,T2TEST", via="is1") for _ in range(4)],
            packet(since + HOUR, "W3NOVIA", via=None),
            # Older than asked for, though logged later (so with higher ids).
            *[packet(since - HOUR, "W3OLD") for _ in range(5)],
        )

        batches: list[list[LoggedPacket]] = []
        async for batch in ctx.packet_log(since, connections=["tnc1"], chunk=1000):
            batches.append(batch)
            if len(batches) <= 3:
                # No database session is open while the plugin works on a batch: a write gets
                # through.  (The row is older than asked for, so it is not handed out itself.)
                await r.log(since - HOUR, "W3OLD")
        assert [len(b) for b in batches] == [1000, 1000, 500]
        flat = [p for b in batches for p in b]
        ids = [p.id for p in flat]
        assert ids == sorted(set(ids))  # each once, in the order they were logged
        assert all(p.ts.utcoffset() == ZERO and p.ts >= since for p in flat)
        assert {p.via for p in flat} == {"tnc1"} and not any(p.duplicate for p in flat)
        assert flat[0] == LoggedPacket(
            id=ids[0],
            ts=since,
            source="W3S0",
            dest="APRS",
            path="",
            info=POSITION,
            via="tnc1",
            duplicate=False,
        )
        assert flat[-1].ts == since + timedelta(seconds=2499) and flat[-1].source == "W3S49"

        # Every connection, with and without the second copies.
        everything = [p for b in await collect(ctx, since) for p in b]
        assert len(everything) == 2500 + 4 + 1
        assert {p.source for p in everything} >= {"K9NET", "W3NOVIA"}
        assert {p.source for p in everything}.isdisjoint({"W3DUP", "W3OLD", "N0TEST-5"})
        [no_via] = [p for p in everything if p.source == "W3NOVIA"]
        assert no_via.via == "" and no_via.path == "" and no_via.info == POSITION
        gated = next(p for p in everything if p.source == "K9NET")
        assert (gated.path, gated.via) == ("TCPIP*,qAC,T2TEST", "is1")
        with_copies = [p for b in await collect(ctx, since, duplicates=True) for p in b]
        assert len(with_copies) == 2505 + 3 and sum(p.duplicate for p in with_copies) == 3
        both = [p for b in await collect(ctx, since, connections=["is1", "tnc1"]) for p in b]
        assert len(both) == 2504
        assert [len(b) for b in await collect(ctx, since, connections="is1")] == [4]  # one id as text

        # Carrying on after a packet already read.
        rest = [p.id for b in await collect(ctx, since, connections=["tnc1"], after_id=ids[1999]) for p in b]
        assert rest == ids[2000:]
        assert await collect(ctx, since, connections=["tnc1"], after_id=ids[-1]) == []
        # A later start, no connections at all, and one that is not there.
        assert sum(len(b) for b in await collect(ctx, since + timedelta(seconds=2400))) == 100 + 5
        assert await collect(ctx, now + HOUR) == []
        assert await collect(ctx, since, connections=[]) == []
        assert await collect(ctx, since, connections=["nothing"]) == []

        # The chunk size is kept between 100 and 5000.
        small = await collect(ctx, since, connections=["tnc1"], chunk=1)
        assert [len(b) for b in small] == [100] * 25
        async with r.station.sm() as s:
            await s.execute(insert(Packet), plain_rows(2700, since + HOUR, "W3T"))
            await s.commit()
        large = await collect(ctx, since, connections=["tnc1"], chunk=1_000_000)
        assert [len(b) for b in large] == [5000, 200]


# ------------------------------------------------------------------- stations
async def test_positions_of_the_names_asked_for(start: Start) -> None:
    async with start("") as r:
        ctx = context(r)
        assert await ctx.positions(["W3NEAR"]) == {}
        many = [f"W3P{i}" for i in range(620)]
        await add(
            r,
            Station(name="W3NEAR", source="W3NEAR", lat=40.1, lon=-75.0),
            Station(name="Marathon", kind="object", source="W3ORG", lat=39.9, lon=-75.2),
            Station(name="W3NOPOS", source="W3NOPOS"),
            Station(name="W3HALF", source="W3HALF", lat=40.0),
            *[Station(name=n, source=n, lat=40 + i / 1000, lon=-75.0) for i, n in enumerate(many)],
        )
        asked = ["W3NEAR", "Marathon", "W3NOPOS", "W3HALF", "W3NEVER", "w3near", "W3NEAR"]
        assert await ctx.positions(asked) == {"W3NEAR": (40.1, -75.0), "Marathon": (39.9, -75.2)}
        assert await ctx.positions(frozenset({"W3NEAR", "W3NEVER"})) == {"W3NEAR": (40.1, -75.0)}
        assert await ctx.positions("W3NEAR") == {"W3NEAR": (40.1, -75.0)}  # one name as text
        # More names than one statement takes.
        with statements(r) as sent:
            found = await ctx.positions([*many, "W3NEVER", "W3NEAR"])
        assert len([q for q in sent if "stations.name IN" in q]) == 2  # 500 names at a time
        assert len(found) == 621 and found["W3P0"] == (40.0, -75.0)
        assert found["W3P619"] == (40 + 619 / 1000, -75.0)
        with statements(r) as sent:
            assert await ctx.positions([]) == {} and await ctx.positions(set()) == {}
        assert not [q for q in sent if "stations.name IN" in q]  # nothing to ask: no query


async def test_new_stations_are_those_first_heard_in_the_stretch(start: Start) -> None:
    async with start("") as r:
        ctx = context(r)
        now = whole_second()
        since = now - DAY
        assert await ctx.new_stations(since, now) == []
        heard_now = {"last_heard": now}
        await add(
            r,
            Station(name="W3OLD", source="W3OLD", first_heard=now - 40 * HOUR, **heard_now),
            Station(name="W3FAR-9", source="W3FAR-9", first_heard=now - 3 * HOUR, **heard_now),
            Station(name="W3RELAY", source="W3RELAY", first_heard=now - 3 * HOUR, last_heard=now - HOUR),
            Station(name="K9NET", source="K9NET", first_heard=since, **heard_now),
            Station(name="Marathon", kind="object", source="W3ORG", first_heard=now - 2 * HOUR, **heard_now),
            Station(name="N0TEST-5", source="N0TEST-5", local=True, first_heard=now - HOUR, **heard_now),
            Station(name="W3NEW", source="W3NEW", first_heard=now - HOUR, **heard_now),
            Station(name="W3LAST", source="W3LAST", first_heard=now - timedelta(minutes=30), **heard_now),
        )
        # Newest first; two first heard at the same moment in the order they were first stored;
        # no objects and nothing of this station's own; the start is inside.
        assert await ctx.new_stations(since, now) == ["W3LAST", "W3NEW", "W3FAR-9", "W3RELAY", "K9NET"]
        assert await ctx.new_stations(since) == ["W3LAST", "W3NEW", "W3FAR-9", "W3RELAY", "K9NET"]
        earlier = now - timedelta(minutes=30)  # the end is not inside
        assert await ctx.new_stations(since, earlier) == ["W3NEW", "W3FAR-9", "W3RELAY", "K9NET"]
        assert await ctx.new_stations(since, now, limit=3) == ["W3LAST", "W3NEW", "W3FAR-9"]
        assert await ctx.new_stations(since, now, 0) == ["W3LAST"]  # at least one is asked for
        assert await ctx.new_stations(since + timedelta(seconds=1), now) == [
            "W3LAST",
            "W3NEW",
            "W3FAR-9",
            "W3RELAY",
        ]
        assert await ctx.new_stations(now - 2 * DAY, since) == ["W3OLD"]


async def test_new_stations_can_be_asked_for_beyond_the_first_thousand(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A station with an internet feed first hears more than a thousand in a day, and a report
    says how many."""
    async with start("") as r:
        ctx = context(r)
        now = whole_second()
        await add(
            r,
            *[
                Station(
                    name=f"W3N{i}", source=f"W3N{i}", first_heard=now - timedelta(seconds=i), last_heard=now
                )
                for i in range(1, 1201)
            ],
        )
        assert len(await ctx.new_stations(now - DAY)) == 1000  # unless more are asked for
        every = await ctx.new_stations(now - DAY, limit=50_000)
        assert len(every) == 1200 and every[0] == "W3N1" and every[-1] == "W3N1200"
        assert await ctx.new_stations(now - DAY, now, 1100) == every[:1100]
        # There is a most, all the same.
        assert _queries.MAX_NEW_STATIONS == 50_000
        monkeypatch.setattr(_queries, "MAX_NEW_STATIONS", 1150)
        assert await ctx.new_stations(now - DAY, limit=50_000) == every[:1150]
        assert await ctx.new_stations(now - DAY, limit=10**9) == every[:1150]


def find_stations_before(rows: list[Station], *patterns: str) -> list[dict[str, Any]]:
    """find_stations as it was before API 2: every row loaded, and matched here."""
    wanted = [p.strip().upper() for p in patterns if p.strip()]
    return [
        schemas.StationOut.model_validate(r).model_dump(mode="json")
        for r in rows
        if not wanted
        or any(fnmatch.fnmatchcase(n.upper(), p) for p in wanted for n in (r.name, r.source) if n)
    ]


async def test_find_stations_finds_what_it_always_found(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with start("") as r:
        ctx = context(r)
        assert await ctx.find_stations() == [] and await ctx.find_stations("W1AW") == []
        await add(
            r,
            Station(name="W1AW", source="W1AW", lat=41.7, lon=-72.7, comment="HQ"),
            Station(name="W1AW-9", source="W1AW-9"),
            Station(name="W1AB", source="W1AB"),
            Station(name="N0TEST-7", source="N0TEST-7"),
            Station(name="Marathon", kind="object", source="W3ORG"),
            Station(name="Aid#1", kind="object", source="W3ORG"),
            Station(name="W1_X", kind="object", source="K1XYZ"),
            Station(name="K1 ABC", kind="object", source="K1XYZ"),
            Station(name="W1A.B", kind="object", source="W1AB"),
            Station(name="100%", kind="object", source="W1PCT"),
            Station(name="w1lower", kind="item", source="W1AW-9"),
            Station(name="[W1]", kind="object", source="W1BRKT"),
        )
        async with r.station.sm() as s:
            everything = list((await s.execute(select(Station).order_by(Station.id))).scalars())

        async def names(*patterns: str) -> list[str]:
            """The names found, having checked them against the old way, and that the database
            was asked for the names and then for the whole rows of those that match."""
            with statements(r) as sent:
                found = await ctx.find_stations(*patterns)
            assert found == find_stations_before(everything, *patterns), patterns
            # Its own two kinds of question (the app asks others about stations meanwhile).
            names_only = "SELECT stations.id, stations.name, stations.source \nFROM stations"
            asked = [q for q in sent if q == names_only or "ORDER BY stations.id" in q]
            # The database compares no names: its capitals are not Python's for every letter.
            assert not any(word in q.lower() for q in asked for word in ("like", "upper(", "lower(")), asked
            if any(p.strip() for p in patterns):
                first, *rest = asked
                assert first == names_only
                assert len(rest) == (1 if found else 0), asked
                assert all("stations.comment" in q and "stations.id IN" in q for q in rest), asked
            else:
                assert len(asked) == 1 and "WHERE" not in asked[0], asked
            return [st["name"] for st in found]

        # Patterns of letters, digits, - and *.
        assert await names("W1AW") == ["W1AW"]
        assert await names("w1aw*") == ["W1AW", "W1AW-9", "w1lower"]  # name or sender
        assert await names("*-9") == ["W1AW-9", "w1lower"]
        assert await names(" marathon ") == ["Marathon"]  # capitals don't matter
        assert await names("W3ORG") == ["Marathon", "Aid#1"]  # by sender
        assert await names("W1LOWER") == ["w1lower"]
        assert await names("W1AW", "N0TEST-*", "W1AW") == ["W1AW", "N0TEST-7"]
        assert await names("*1*") == [
            "W1AW",
            "W1AW-9",
            "W1AB",
            "Aid#1",
            "W1_X",
            "K1 ABC",
            "W1A.B",
            "100%",
            "w1lower",
            "[W1]",
        ]
        assert await names("NOBODY") == []
        assert len(await names("*")) == 12
        # Anything else in a pattern means what it always meant.
        assert await names("W1A?") == ["W1AW", "W1AB", "W1A.B"]  # the last by sender
        assert await names("W1_*") == ["W1_X"]  # _ is itself, not "any one"
        assert await names("AID#*") == ["Aid#1"]
        assert await names("W1A[WB]") == ["W1AW", "W1AB", "W1A.B"]
        assert await names("W1%") == []  # % is itself, not "anything"
        assert await names("100%") == ["100%"]
        assert await names("K1 *") == ["K1 ABC"]
        assert await names("W1A.B") == ["W1A.B"]
        assert await names("[[]W1]") == ["[W1]"]
        assert await names("W1AW", "W1A?") == ["W1AW", "W1AB", "W1A.B"]
        # No pattern, or only empty ones: all of them.
        assert len(await names()) == 12
        assert len(await names("  ", "")) == 12
        # Many patterns.
        lots = [f"W9X{i}" for i in range(300)]
        assert await names(*lots) == []
        assert await names(*lots, "W1AB") == ["W1AB", "W1A.B"]

        # The whole of each station is there, in the shape of the station event.
        [found] = await ctx.find_stations("w1aw")
        assert (found["name"], found["lat"], found["lon"], found["comment"]) == ("W1AW", 41.7, -72.7, "HQ")
        assert found["kind"] == "station" and datetime.fromisoformat(found["last_heard"]).tzinfo is not None

        # The same answers when the names are matched in a thread and the rows read a few at a
        # time, as for a long list of stations.
        monkeypatch.setattr(_queries, "THREAD_ABOVE", 0)
        monkeypatch.setattr(_queries, "IN_CHUNK", 3)
        for patterns in (["*1*"], ["w1aw*", "W3ORG"], ["*"], ["W1A?"], ["NOBODY"], []):
            with statements(r) as sent:
                found_now = await ctx.find_stations(*patterns)
            assert found_now == find_stations_before(everything, *patterns), patterns
            if patterns:
                whole_rows = [q for q in sent if "stations.id IN" in q and "ORDER BY stations.id" in q]
                assert len(whole_rows) == -(-len(found_now) // 3)
        # A row that stopped matching between the two looks is left out.  (And the names of a
        # long list are gone through in a thread, not where the app does everything else.)
        threads: list[threading.Thread] = []

        def every_row(names: list[tuple[int, str, str]], wanted: list[str]) -> list[int]:
            threads.append(threading.current_thread())
            return sorted(row[0] for row in names)

        monkeypatch.setattr(_queries, "_matching", every_row)
        assert [st["name"] for st in await ctx.find_stations("W1AW")] == ["W1AW"]
        assert len(threads) == 1 and threads[0] is not threading.main_thread()


async def test_find_stations_goes_by_pythons_capitals_not_the_databases(start: Start) -> None:
    """Some letters have capitals that are spelled with other letters.  The app has always found
    such names by Python's rule; a database has its own, which differs from one to the next."""
    async with start("") as r:
        ctx = context(r)
        await add(
            r,
            Station(name="stra\u00dfe", kind="object", source="W3ORG"),  # eszett: STRASSE in capitals
            Station(name="\u017fAT", kind="object", source="W3ORG"),  # long s: SAT
            Station(name="w1\u0131w", kind="item", source="W3ORG"),  # dotless i: W1IW
            Station(name="W1IW", source="W1IW"),
            Station(name="Stra\u00dfe 2", kind="object", source="K1XYZ"),
        )
        async with r.station.sm() as s:
            everything = list((await s.execute(select(Station).order_by(Station.id))).scalars())

        async def names(*patterns: str) -> list[str]:
            found = await ctx.find_stations(*patterns)
            assert found == find_stations_before(everything, *patterns), patterns
            return [st["name"] for st in found]

        assert await names("STRASSE") == ["stra\u00dfe"]
        assert await names("strasse") == ["stra\u00dfe"]
        assert await names("SAT") == ["\u017fAT"]
        assert await names("W1IW") == ["w1\u0131w", "W1IW"]
        assert await names("w1iw") == ["w1\u0131w", "W1IW"]
        assert await names("STRASS*") == ["stra\u00dfe", "Stra\u00dfe 2"]
        assert await names("*SSE") == ["stra\u00dfe"]
        assert await names("S?T", "*SE 2") == ["\u017fAT", "Stra\u00dfe 2"]
        assert await names("STRA\u00dfE") == ["stra\u00dfe"]  # the pattern's capitals are Python's too
        assert await names("STRAE", "STRA?E") == []


# -------------------------------------------------------- messages and alerts
async def test_message_counts(start: Start) -> None:
    async with start("") as r:
        ctx = context(r)
        assert await ctx.message_counts() == MessageCounts(0, 0, 0, 0)
        now = whole_second()
        since = now - DAY
        await add(
            r,
            message(now - HOUR, "in", "W3NEAR"),
            message(now - HOUR, "in", "W3NEAR", read=False),
            message(now - HOUR, "out", "W3NEAR", "acked"),
            message(now - HOUR, "out", "W3NEAR", "failed"),
            message(now - HOUR, "out", "W3NEAR", "pending"),
            message(now - HOUR, "ovh", "W3NEAR"),  # overheard: between two other stations
            message(since - 6 * HOUR, "in", "W3OLD", read=False),
            message(since - 6 * HOUR, "out", "W3OLD", "failed"),
            message(since, "in", "W3EDGE"),  # the start is inside
            message(now, "out", "W3EDGE", "failed"),  # the end is not
        )
        assert await ctx.message_counts(since, now) == MessageCounts(
            received=3, sent=3, unacknowledged=1, unread=2
        )
        # Unread is what is unread now, whatever stretch is asked about.
        assert await ctx.message_counts(since - DAY, since) == MessageCounts(1, 1, 1, 2)
        assert await ctx.message_counts(now + HOUR) == MessageCounts(0, 0, 0, 2)
        assert await ctx.message_counts() == MessageCounts(4, 5, 3, 2)  # all that are kept
        assert await ctx.message_counts(since) == MessageCounts(3, 4, 2, 2)
        assert await ctx.message_counts(end=since) == MessageCounts(1, 1, 1, 2)
        await r.station.mark_read("W3NEAR")
        assert (await ctx.message_counts()).unread == 1


async def test_recent_contacts_are_the_stations_last_written_with(start: Start) -> None:
    async with start("telegram") as r:
        ctx = context(r)
        assert await ctx.recent_contacts() == []
        now = whole_second()

        def ago(minutes: int) -> datetime:
            return now - timedelta(minutes=minutes)

        await add(
            r,
            message(ago(1), "in", "W3NEW"),
            message(ago(2), "out", "W3OUT"),
            message(ago(3), "in", "w3new"),  # the same station again
            Message(  # to a group this station listens to: the sender counts, the group does not
                ts=ago(4),
                direction="in",
                source="W3GRP",
                addressee="CQ",
                peer="CQ",
                text="Anyone?",
                status="received",
            ),
            message(ago(5), "out", "CQ"),
            message(ago(6), "out", "N0TEST-5"),  # this station itself
            message(ago(7), "in", "N0TEST-5"),
            message(ago(8), "in", "NOT A CALL"),
            message(ago(9), "in", "W3TOOLONG1-12"),
            message(ago(10), "ovh", "W3OVH"),  # overheard
            message(ago(11), "out", "W3OLD-7"),
            message(ago(12), "in", "W3OLDER"),
            message(ago(13), "in", "W3OUT"),  # already listed, from the newer one sent to it
        )
        everyone = ["W3NEW", "W3OUT", "W3GRP", "W3OLD-7", "W3OLDER"]
        assert await ctx.recent_contacts() == everyone
        assert await ctx.recent_contacts(2) == ["W3NEW", "W3OUT"]
        assert await ctx.recent_contacts(0) == ["W3NEW"]  # at least one is asked for
        assert await ctx.recent_contacts(incoming_only=True) == ["W3NEW", "W3GRP", "W3OLDER", "W3OUT"]
        assert await ctx.recent_contacts(3, incoming_only=True) == ["W3NEW", "W3GRP", "W3OLDER"]
        # What the Telegram bridge offers as buttons is the same list.
        bridge = r.plugin("telegram")
        assert await bridge._recent() == await ctx.recent_contacts(telegram.SUGGEST)
        assert await bridge._recent(incoming=True) == await ctx.recent_contacts(
            telegram.SUGGEST, incoming_only=True
        )
        # Never more than fifty.
        await add(r, *[message(ago(20 + i), "in", f"W3C{i}") for i in range(60)])
        many = await ctx.recent_contacts(99)
        assert len(many) == 50 and many[:6] == [*everyone, "W3C0"] and len(set(many)) == 50


async def test_alert_counts_by_kind(start: Start) -> None:
    async with start("") as r:
        ctx = context(r, "demo")
        now = whole_second()
        since = now - DAY
        assert await ctx.alert_counts(since) == {}

        def alert(when: datetime, kind: str) -> Alert:
            return Alert(ts=when, kind=kind, station="W1AW", text=f"{kind} alert", read=True)

        await add(
            r,
            *[alert(now - HOUR, "watch") for _ in range(3)],
            alert(now - 2 * HOUR, "range"),
            alert(now - 2 * HOUR, "emergency"),
            *[alert(since - HOUR, "watch") for _ in range(2)],
            alert(since - HOUR, "comeback"),
            alert(since, "edge"),  # the start is inside
        )
        raised = await ctx.alert("W1AW", "Something of the plugin's own")
        assert raised["kind"] == "demo"
        got = await ctx.alert_counts(since)
        # Most frequent first, then by kind; the plugin's own kind is among them.
        assert list(got.items()) == [("watch", 3), ("demo", 1), ("edge", 1), ("emergency", 1), ("range", 1)]
        assert await ctx.alert_counts(since, now - timedelta(minutes=90)) == {
            "edge": 1,
            "emergency": 1,
            "range": 1,
        }
        assert list((await ctx.alert_counts(since - DAY, since)).items()) == [("watch", 2), ("comeback", 1)]
        assert await ctx.alert_counts(now + HOUR) == {}
        # The operator can clear them: this is for a report, not for a plugin's memory.
        assert (await r.client.delete("/api/alerts")).status_code == 204
        assert await ctx.alert_counts(since - DAY) == {}


# ------------------------------------------------------------- the heard log
async def test_heard_log_by_transmitter(start: Start) -> None:
    async with start("digiwatch", DIGIWATCH_TOP="2") as r:
        ctx = context(r)
        # A second radio.
        stub2 = TncStub()
        server2 = await asyncio.start_server(stub2.handle, "127.0.0.1", 0)
        second = {
            "id": "rx2",
            "name": "Second",
            "host": "127.0.0.1",
            "port": server2.sockets[0].getsockname()[1],
        }
        cfg = (await r.client.get("/api/config")).json()
        await save(r, tncs=[cfg["tncs"][0], second])
        assert ctx.radios() == {"tnc1": "TNC", "rx2": "Second"}
        assert await ctx.heard_log() == []

        now = whole_second()
        month = heard.month_of(now)
        min10, hour9 = now - timedelta(minutes=10), now - 9 * HOUR
        rows = [
            # connection, month, callsign, direct, relayed, last heard
            ("tnc1", month, "W3BIG-1", 10, 300, now - HOUR),
            ("rx2", month, "W3BIG-1", 5, 100, min10),
            ("tnc1", month - 1, "W3BIG-1", 1, 100, now - 35 * DAY),
            ("tnc1", month - 2, "W3BIG-1", 0, 1000, now - 65 * DAY),
            ("tnc1", month, "W3TIE-1", 0, 60, now - HOUR),
            ("tnc1", month, "W3MID-1", 0, 60, hour9),
            ("tnc1", month, "W3SMALL-1", 2, 5, now - HOUR),
            ("rx2", month - 1, "W3LOW-1", 0, 30, now - 40 * DAY),
            ("tnc1", month, "W3MISSED", 0, 0, None),  # known to transmit, never heard
            ("is1", month, "W3NET-1", 0, 900, now - HOUR),  # not a radio
            ("tnc1", month, "N0TEST-5", 50, 999, now - HOUR),  # this station itself
        ]
        await add(
            r,
            *[
                HeardStation(conn=conn, month=m, call=call, direct=direct, relayed=relayed, last_heard=when)
                for conn, m, call, direct, relayed, when in rows
            ],
        )

        # This month and last, both radios added up; most relayed first, then by callsign.
        assert await ctx.heard_log() == [
            HeardEntry("W3BIG-1", direct=16, relayed=500, last_heard=min10),
            HeardEntry("W3MID-1", 0, 60, hour9),
            HeardEntry("W3TIE-1", 0, 60, now - HOUR),
            HeardEntry("W3LOW-1", 0, 30, now - 40 * DAY),
            HeardEntry("W3SMALL-1", 2, 5, now - HOUR),
            HeardEntry("W3MISSED", 0, 0, None),
        ]
        this_month = await ctx.heard_log(months=1)
        assert this_month[0] == HeardEntry("W3BIG-1", 15, 400, min10)
        assert "W3LOW-1" not in [e.call for e in this_month]
        kept = await ctx.heard_log(months=0)  # everything kept
        assert kept[0] == HeardEntry("W3BIG-1", 16, 1500, min10) and len(kept) == 6
        assert [e.call for e in await ctx.heard_log(limit=3)] == ["W3BIG-1", "W3MID-1", "W3TIE-1"]
        assert [e.call for e in await ctx.heard_log(limit=0)] == ["W3BIG-1"]  # at least one is asked for
        assert [e.call for e in await ctx.heard_log(min_relayed=31)] == ["W3BIG-1", "W3MID-1", "W3TIE-1"]

        # The digipeater watch picks its digipeaters this way.
        watch = r.plugin("digiwatch")
        await watch.choose()
        picked = [e.call for e in await ctx.heard_log(months=2, min_relayed=digiwatch.MIN_RELAYS, limit=2)]
        assert picked == watch.picked == ["W3BIG-1", "W3MID-1"]

        # Certain callsigns: every one that was heard, however many are asked for at most.
        asked = ["w3low-1", "W3BIG-1", "W3NEVER-1", "W3NET-1", "N0TEST-5", " W3MID-1 "]
        some = await ctx.heard_log(asked, months=0, limit=1)
        assert some == [
            HeardEntry("W3BIG-1", 16, 1500, min10),
            HeardEntry("W3MID-1", 0, 60, hour9),
            HeardEntry("W3LOW-1", 0, 30, now - 40 * DAY),
        ]
        assert all(e.last_heard is not None and e.last_heard.utcoffset() == ZERO for e in some)
        assert watch.last_heard["W3MID-1"] == hour9  # what the digipeater watch read for itself
        assert [e.call for e in await ctx.heard_log(["W3LOW-1", "W3BIG-1"], months=1)] == ["W3BIG-1"]
        assert await ctx.heard_log("W3MID-1") == [HeardEntry("W3MID-1", 0, 60, hour9)]  # one as text
        assert await ctx.heard_log([]) == [] and await ctx.heard_log(["N0TEST-5", "W3NET-1"]) == []

        # More callsigns than one statement takes.
        lots = [f"W3X{i}" for i in range(600)]
        await add(
            r,
            *[
                HeardStation(conn="tnc1", month=month, call=c, direct=1, relayed=i % 7, last_heard=now)
                for i, c in enumerate(lots)
            ],
        )
        with statements(r) as sent:
            found = await ctx.heard_log([*lots, "W3BIG-1", "W3NEVER-1"], months=0, limit=5)
        assert len([q for q in sent if "heard_stations.call IN" in q]) == 2  # 500 callsigns at a time
        assert len(found) == 601 and found[0].call == "W3BIG-1"
        assert [(e.relayed, e.call) for e in found[1:]] == sorted(
            ((i % 7, c) for i, c in enumerate(lots)), key=lambda e: (-e[0], e[1])
        )
        assert len(await ctx.heard_log(limit=5000)) == 606  # under the most that is handed out

        # With no radio switched on there is nothing to add up.
        await save(r, tncs=[cfg["tncs"][0] | {"enabled": False}, second | {"enabled": False}])
        assert ctx.radios() == {} and await ctx.heard_log() == [] and await ctx.heard_log(lots) == []
        server2.close()


# -------------------------------------------------------------- send_message
async def messages_kept(station: AprsStation) -> int:
    async with station.sm() as s:
        return int((await s.execute(select(func.count()).select_from(Message))).scalar_one())


async def test_send_message_refuses_what_cannot_be_sent_before_anything_is_queued(start: Start) -> None:
    async with start("") as r:
        ctx = context(r)
        for to in ("TOOLONG-10", "", "   "):
            with pytest.raises(AprsError, match="addressee must be 1-9 characters"):
                await ctx.send_message(to, "hello")
        # What the Messages page refuses too: anything but letters, digits and hyphens.
        for to in ("W1AW:9", "W1 AW", "W1AW*", "W1AW,W2", "ÄBC"):
            with pytest.raises(AprsError, match="letters, digits and hyphens"):
                await ctx.send_message(to, "hello")
        with pytest.raises(AprsError, match="empty"):
            await ctx.send_message("W1AW", "   ")
        assert await messages_kept(r.station) == 0
        await r.station.tick()  # nothing was left behind for the next round to trip over

        sent = await ctx.send_message(" w1aw-9 ", "hello there")
        assert [(m["addressee"], m["text"], m["direction"]) for m in sent] == [
            ("W1AW-9", "hello there", "out")
        ]
        on_air = await r.stub.next_tx()
        assert (on_air.addressee, on_air.text) == ("W1AW-9", "hello there")
        assert len(await ctx.send_message("W1AW-1234", "x" * 100)) == 2  # nine characters; split in two

        await switch_tx(r, False)
        with pytest.raises(TxDisabled, match="transmit is turned off"):
            await ctx.send_message("W1AW", "hello")
        assert await messages_kept(r.station) == 3
        await switch_tx(r, True)

        # A connection that is down is no error: the message waits.
        cfg = (await r.client.get("/api/config")).json()
        await save(r, tncs=[cfg["tncs"][0] | {"port": unused_port()}])

        async def down() -> bool:
            return not r.station.tncs[r.conn].connected

        await eventually(down)
        r.station.tncs[r.conn].connected_since = time.time() - 60  # left over; it is not connected
        assert ctx.connections() == [Connection("tnc1", "TNC", True, True, False, None, None)]
        [waiting] = await ctx.send_message("W1AW", "are you there")
        assert (waiting["status"], waiting["tries"], waiting["via"]) == ("pending", 0, None)
        assert await messages_kept(r.station) == 4


async def test_a_queued_message_that_cannot_be_sent_fails_and_the_rest_go_out(start: Start) -> None:
    """A message with an addressee APRS cannot carry used to stop every round of sending."""
    async with start("") as r:
        seen: list[tuple[str, Any]] = []
        r.station.hub.listeners.append(lambda kind, data: seen.append((kind, data)))
        now = datetime.now(UTC)

        def queued(when: datetime, to: str, text: str, msgno: str) -> Message:
            return message(when, "out", to, "pending", text=text, msgno=msgno, tries=0, next_try=when)

        bad = queued(now - timedelta(seconds=2), "TOOLONGCALL", "never", "7")
        good = queued(now - timedelta(seconds=1), "W1AW", "still goes", "8")
        await add(r, bad, good)
        await r.station.tick()  # does not raise
        on_air = await r.stub.next_tx()
        assert (on_air.addressee, on_air.text) == ("W1AW", "still goes")
        async with r.station.sm() as s:
            rows = {m.msgno: m for m in (await s.execute(select(Message))).scalars()}
        assert (rows["7"].status, rows["7"].next_try, rows["7"].tries) == ("failed", None, 0)
        assert (rows["8"].status, rows["8"].tries) == ("pending", 1)
        assert [d["status"] for kind, d in seen if kind == "message" and d["msgno"] == "7"] == ["failed"]
        await r.station.tick()  # and the round after it is an ordinary one
        assert [d["status"] for kind, d in seen if kind == "message" and d["msgno"] == "7"] == ["failed"]


# ---------------------------------------------------- a plugin in the whole app
KEEPER = """
from app.plugins import Plugin


class Keeper(Plugin):
    name = "keeper"
    title = "Keeper"
    description = "Counts how often it was started, and keeps the settings it was told about."
    internet = ""

    async def start(self):
        self.left = await self.ctx.store.get("left")
        self.starts = await self.ctx.store.get("starts", 0) + 1
        await self.ctx.store.set("starts", self.starts)
        self.configs = []

    async def on_config(self, data):
        self.configs.append(data)

    async def stop(self):
        await self.ctx.store.set("left", {"after": self.starts, "configs": len(self.configs)})

    def status(self):
        return {"Starts": self.starts}
"""


async def test_a_plugins_store_outlasts_a_restart(start: Start, tmp_path: Path) -> None:
    (tmp_path / "no-plugins").mkdir()
    (tmp_path / "no-plugins" / "keeper.py").write_text(KEEPER)
    async with start("keeper") as r:
        keeper = r.plugin("keeper")
        assert (keeper.starts, keeper.left) == (1, None)
        assert isinstance(keeper.ctx.store, PluginStore)
        await keeper.ctx.store.set(
            "picked", {"calls": ["W1AW", "W3DIGI-1"], "since": "2026-01-05T12:00:00+00:00"}
        )
        # Another plugin has a store of its own.
        other = context(r, "other")
        assert await other.store.get("starts") is None and await other.store.keys() == []
        await other.store.set("starts", 40)
    async with start("keeper") as r:
        keeper = r.plugin("keeper")
        assert keeper.starts == 2
        assert keeper.left == {"after": 1, "configs": 0}  # saved from stop(), as the app shut down
        assert await keeper.ctx.store.keys() == ["left", "picked", "starts"]
        assert await keeper.ctx.store.get("picked") == {
            "calls": ["W1AW", "W3DIGI-1"],
            "since": "2026-01-05T12:00:00+00:00",
        }
        assert await context(r, "other").store.get("starts") == 40
        assert (await r.state("keeper"))["status"] == {"Starts": 2}
        async with r.station.sm() as s:
            kept = (await s.execute(select(PluginData.plugin, PluginData.key))).tuples().all()
        assert sorted(kept) == [
            ("keeper", "left"),
            ("keeper", "picked"),
            ("keeper", "starts"),
            ("other", "starts"),
        ]


async def test_plugins_are_told_of_saved_settings_without_the_passcodes(start: Start, tmp_path: Path) -> None:
    (tmp_path / "no-plugins").mkdir()
    (tmp_path / "no-plugins" / "keeper.py").write_text(KEEPER)
    async with start("keeper") as r:
        keeper = r.plugin("keeper")
        for_the_page: list[dict[str, Any]] = []  # what a browser is sent, after the plugins
        r.station.hub.listeners.append(
            lambda kind, data: for_the_page.append(data) if kind == "config" else None
        )
        is_stub = IsStub()
        server = await asyncio.start_server(is_stub.handle, "127.0.0.1", 0)
        internet = {
            "id": "is1",
            "kind": "aprsis",
            "name": "APRS-IS",
            "host": "127.0.0.1",
            "port": server.sockets[0].getsockname()[1],
            "passcode": "12345",
            "filter": "r/40/-75/50",
        }
        cfg = (await r.client.get("/api/config")).json()
        await save(r, tncs=[cfg["tncs"][0], internet], watch_calls="W1AW*")

        async def told() -> bool:
            return bool(keeper.configs)

        await eventually(told)
        [got] = keeper.configs
        assert [t["id"] for t in got["tncs"]] == ["tnc1", "is1"]
        assert all("passcode" not in t for t in got["tncs"]) and "12345" not in repr(got)
        # Everything else is as the Settings page gets it.
        [page] = for_the_page
        assert [t["passcode"] for t in page["tncs"]] == ["-1", "12345"]
        assert got["tncs"] == [{k: v for k, v in t.items() if k != "passcode"} for t in page["tncs"]]
        assert {k: v for k, v in got.items() if k != "tncs"} == {k: v for k, v in page.items() if k != "tncs"}
        assert got["watch_calls"] == "W1AW*" and got["tncs"][1]["filter"] == "r/40/-75/50"
        assert (await r.client.get("/api/config")).json()["tncs"][1]["passcode"] == "12345"
        server.close()
