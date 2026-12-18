"""The plugin API as a promise: what ``app.plugins`` exports, and the shape of every call.

A change here is a change for everyone who wrote a plugin.  Within a major version things are
only added, so a test below that fails because something was renamed, removed or reordered is
saying the change breaks plugins; one that fails because something was added wants its snapshot,
``API_VERSION`` and the list of changes in docs/plugins.md brought up to date together.

The plugins that ship with the app are held to the same API: their source is read for ways
around it, and at the end of this file all six are run in the whole app (a test TNC, a fake
Telegram) to see that none reaches for ``ctx.station``.  Nothing before those last tests starts
the app."""

import ast
import dataclasses
import inspect
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import app.plugins as api
from app.models import HeardStation, Station
from app.plugins import Plugin, PluginContext, PluginStore
from app.plugins import base as base_module
from app.services import aprs, heard, station
from tests.api.test_integration import eventually
from tests.plugins import test_station_watch as station_watch
from tests.plugins.test_station_watch import CHAT, POSITION, Run, Start, unusual_ready

PACKAGE = Path(api.__file__).parent
BUILT_IN = ("telegram", "comeback", "digiwatch", "coverage", "digest", "unusual")

EXPORTS = [
    "API_VERSION",
    "AprsError",
    "Connection",
    "ConnectionCount",
    "HeardEntry",
    "HeardSummary",
    "KM_PER_MILE",
    "LogRange",
    "LoggedPacket",
    "MAX_MESSAGE_TEXT",
    "MessageCounts",
    "PacketCounts",
    "ParsedPacket",
    "PathInfo",
    "Plugin",
    "PluginContext",
    "PluginError",
    "PluginStore",
    "Position",
    "StoreError",
    "TxDisabled",
    "distance_km",
    "format_distance",
    "format_span",
    "parse_packet",
    "parse_time",
    "read_path",
    "split_message",
]

CONTEXT = {
    "__init__": "(self, name: str, station: AprsStation, env: Mapping[str, str]) -> None",
    "add_aprsis_filter": "(self, terms: str) -> None",
    "alert": "(self, station: str, text: str, kind: str = '', detail: str = '') -> dict[str, Any]",
    "alert_counts": "(self, start: datetime, end: datetime | None = None) -> dict[str, int]",
    "block_calls": "(self) -> list[str]",
    "connection_names": "(self, via: str | None) -> str",
    "connections": "(self) -> list[Connection]",
    "find_stations": "(self, *patterns: str) -> list[dict[str, Any]]",
    "flag": "(self, key: str, default: bool = False) -> bool",
    "heard_between": "(self, connection: str, start: datetime, end: datetime | None = None) -> HeardSummary",
    "heard_log": (
        "(self, calls: Collection[str] | None = None, *, months: int = 2, min_relayed: int = 0, "
        "limit: int = 200) -> list[HeardEntry]"
    ),
    "is_muted": "(self, call: str) -> bool",
    "log_range": "(self, connections: Collection[str] | None = None) -> LogRange",
    "message_counts": "(self, start: datetime | None = None, end: datetime | None = None) -> MessageCounts",
    "mute_calls": "(self) -> list[str]",
    "my_position": "(self) -> tuple[float, float] | None",
    "new_stations": "(self, start: datetime, end: datetime | None = None, limit: int = 1000) -> list[str]",
    "packet_counts": "(self, start: datetime, end: datetime | None = None) -> PacketCounts",
    "packet_log": (
        "(self, since: datetime, *, connections: Collection[str] | None = None, after_id: int = 0, "
        "chunk: int = 2000, duplicates: bool = False) -> AsyncIterator[list[LoggedPacket]]"
    ),
    "positions": "(self, names: Collection[str]) -> dict[str, tuple[float, float]]",
    "radios": "(self) -> dict[str, str]",
    "recent_contacts": "(self, limit: int = 6, *, incoming_only: bool = False) -> list[str]",
    "send_message": (
        "(self, to: str, text: str, path: str | None = None, tx_on: str | None = None) "
        "-> list[dict[str, Any]]"
    ),
    "set_quiet": "(self, call: str, how: str) -> None",
    "setting": "(self, key: str, default: str = '') -> str",
    "transmit_state": "(self) -> Literal['on', 'paused', 'off']",
    "warnings": "(self) -> list[str]",
    "watch_calls": "(self) -> list[str]",
}
# mycall is read as a value.  station is the app's own internals, outside the API: it is still
# there for older plugins, and what it hands out is promised to be nothing in particular.
CONTEXT_VALUES = {"mycall": "(self) -> str", "station": "(self) -> Any"}
# Which of the calls are awaited, which is the stream of the packet log, and which answer at
# once from what the app holds in memory.
AWAITED = {
    "add_aprsis_filter",
    "alert",
    "alert_counts",
    "find_stations",
    "heard_between",
    "heard_log",
    "log_range",
    "message_counts",
    "new_stations",
    "packet_counts",
    "positions",
    "recent_contacts",
    "send_message",
    "set_quiet",
}
STREAMED = {"packet_log"}

STORE = {
    "__init__": "(self, plugin: str, sessions: Callable[[], async_sessionmaker[AsyncSession]]) -> None",
    "delete": "(self, key: str) -> None",
    "get": "(self, key: str, default: Any = None) -> Any",
    "keys": "(self) -> list[str]",
    "set": "(self, key: str, value: Any) -> None",
}

PLUGIN = {
    "__init__": "(self, ctx: PluginContext) -> None",
    "first_time": "(self, kind: str, ident: Any) -> bool",
    "on_event": "(self, event: str, data: dict[str, Any]) -> None",
    "run": "(self) -> None",
    "start": "(self) -> None",
    "status": "(self) -> dict[str, Any]",
    "stop": "(self) -> None",
}
PLUGIN_SETTINGS = {
    "name": "",
    "title": "",
    "description": "",
    "internet": None,
    "internet_required": True,
}

HELPERS = {
    "distance_km": "(lat1: float, lon1: float, lat2: float, lon2: float) -> float",
    "format_distance": "(km: float, units: str = 'mi') -> str",
    "format_span": "(gap: timedelta) -> str",
    "parse_packet": "(source: str, dest: str, path: str, info: str) -> ParsedPacket",
    "parse_time": "(value: object) -> datetime | None",
    "read_path": "(source: str, path: str) -> PathInfo",
    "split_message": "(text: str) -> list[str]",
}

RECORDS = {
    "Connection": ("id", "name", "radio", "enabled", "connected", "connected_since", "warning"),
    "ConnectionCount": ("packets", "stations"),
    "HeardEntry": ("call", "direct", "relayed", "last_heard"),
    "HeardSummary": ("packets", "stations", "direct"),
    "LogRange": ("oldest", "newest"),
    "LoggedPacket": ("id", "ts", "source", "dest", "path", "info", "via", "duplicate"),
    "MessageCounts": ("received", "sent", "unacknowledged", "unread"),
    "PacketCounts": ("packets", "stations", "sent", "by_connection"),
    "ParsedPacket": (
        "source",
        "dest",
        "type",
        "error",
        "third_party",
        "position",
        "comment",
        "name",
        "addressee",
        "text",
        "msgno",
        "status",
        "weather",
        "telemetry",
    ),
    "PathInfo": ("by_radio", "relayed", "heard_from", "direct", "digipeaters", "igate"),
    "Position": ("lat", "lon", "symbol_table", "symbol_code", "course", "speed_knots", "altitude_ft"),
}


class _AsWritten(str):
    """An annotation shown the way it is written in the source, without quotes."""

    def __repr__(self) -> str:
        return str(self)


def shape(function: Any) -> str:
    """A function's parameters and what it returns, as its ``def`` line has them."""
    sig = inspect.signature(function)

    def bare(annotation: Any) -> Any:
        return annotation if annotation is inspect.Signature.empty else _AsWritten(annotation)

    return str(
        sig.replace(
            parameters=[p.replace(annotation=bare(p.annotation)) for p in sig.parameters.values()],
            return_annotation=bare(sig.return_annotation),
        )
    )


def public(cls: type) -> dict[str, Any]:
    """What a class itself defines for a plugin to use."""
    return {n: o for n, o in vars(cls).items() if n == "__init__" or not n.startswith("_")}


# ---------------------------------------------------------------- the surface
def test_the_version() -> None:
    assert api.API_VERSION == (2, 0)


def test_what_the_package_exports() -> None:
    assert sorted(api.__all__) == sorted(EXPORTS)
    assert len(set(api.__all__)) == len(api.__all__)
    for name in api.__all__:
        assert getattr(api, name) is not None, name
    scope: dict[str, Any] = {}
    exec("from app.plugins import *", scope)  # what a plugin that imports everything gets
    assert set(EXPORTS) <= set(scope)
    # A message to a connection that is down is queued, not refused: there is nothing to catch.
    assert "TncNotConnected" not in api.__all__ and not hasattr(api, "TncNotConnected")


def test_the_older_import_path_and_the_exceptions_are_the_same_objects() -> None:
    assert base_module.Plugin is api.Plugin
    assert base_module.PluginContext is api.PluginContext
    assert base_module.PluginError is api.PluginError
    # A plugin that imported these from the app's services catches the same exceptions.
    assert api.TxDisabled is station.TxDisabled
    assert api.AprsError is aprs.AprsError
    assert issubclass(api.StoreError, ValueError) and issubclass(api.PluginError, RuntimeError)


def test_the_constants() -> None:
    assert api.MAX_MESSAGE_TEXT == aprs.MAX_MESSAGE_TEXT == 67
    assert api.KM_PER_MILE == 1.609344


def test_every_call_of_the_context() -> None:
    found = public(PluginContext)
    calls = {n: shape(o) for n, o in found.items() if inspect.isfunction(o)}
    assert calls == CONTEXT
    values = {n: o for n, o in found.items() if isinstance(o, property)}
    assert {n: shape(o.fget) for n, o in values.items()} == CONTEXT_VALUES
    assert all(o.fset is None and o.fdel is None for o in values.values())  # read, never set
    assert set(found) == set(calls) | set(values)  # nothing else: no stray class attributes
    assert inspect.get_annotations(PluginContext) == {"store": "PluginStore"}
    assert {n for n in calls if inspect.iscoroutinefunction(found[n])} == AWAITED
    assert {n for n in calls if inspect.isasyncgenfunction(found[n])} == STREAMED


def test_every_call_of_the_store() -> None:
    found = public(PluginStore)
    assert {n: shape(o) for n, o in found.items()} == STORE
    assert all(inspect.iscoroutinefunction(found[n]) for n in ("get", "set", "delete", "keys"))


def test_what_a_plugin_class_is_given() -> None:
    found = public(Plugin)
    assert {n: shape(o) for n, o in found.items() if inspect.isfunction(o)} == PLUGIN
    assert {n: o for n, o in found.items() if not inspect.isfunction(o)} == PLUGIN_SETTINGS


def test_every_helper() -> None:
    helpers = {n: getattr(api, n) for n in api.__all__ if inspect.isfunction(getattr(api, n))}
    assert {n: shape(f) for n, f in helpers.items()} == HELPERS
    assert not any(inspect.iscoroutinefunction(f) for f in helpers.values())  # plain computation


def test_every_record() -> None:
    records = {n: getattr(api, n) for n in api.__all__ if dataclasses.is_dataclass(getattr(api, n))}
    assert {n: tuple(f.name for f in dataclasses.fields(r)) for n, r in records.items()} == RECORDS
    for name, record in records.items():
        assert record.__dataclass_params__.frozen, name  # read-only
        assert "__slots__" in vars(record) and "__dict__" not in vars(record), name
        assert record.__module__ == "app.plugins._types", name


# ------------------------------------------------------ what a plugin may touch
INTERNALS = ("sqlalchemy", "app.models", "app.services", "app.api", "app.core", "app.plugins.base")


def imported(tree: ast.AST, package: str = "app.plugins") -> list[str]:
    """Every module a file imports.  ``from a import b`` counts as ``a`` and as ``a.b``."""
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            parts = package.split(".")
            parts = parts[: len(parts) - (node.level - 1)] if node.level else []
            module = ".".join([*parts, *([node.module] if node.module else [])])
            found += [module, *[f"{module}.{alias.name}" for alias in node.names]]
    return found


def is_inside(module: str, *roots: str) -> bool:
    return any(module == root or module.startswith(root + ".") for root in roots)


def reaching_in(source: str) -> list[str]:
    """What a plugin's source does that goes around the plugin API: nothing, when it keeps to
    ``from app.plugins import ...`` and ``self.ctx``."""
    tree = ast.parse(source)
    found = [
        f"imports {module}"
        for module in imported(tree)
        if is_inside(module, *INTERNALS) or module.startswith("app.plugins._")
    ]
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in ("station", "_station"):
            holder = node.value
            name = holder.attr if isinstance(holder, ast.Attribute) else getattr(holder, "id", "")
            if name == "ctx":
                found.append(f"line {node.lineno}: uses ctx.{node.attr}")
    return sorted(set(found))


def test_the_check_on_plugins_sees_every_way_around_the_api() -> None:
    clean = (
        "import asyncio\nimport httpx\nfrom datetime import datetime\n"
        "from app.plugins import Plugin, PluginError, read_path\n\n"
        "class P(Plugin):\n"
        "    async def start(self):\n"
        "        self.me = self.ctx.my_position()\n"
        "        self.station = self.ctx.mycall\n"  # its own attribute of that name is its business
        "        self.radios = self.ctx.radios()\n"
    )
    assert reaching_in(clean) == []
    for line, problem in (
        ("from sqlalchemy import select", "imports sqlalchemy"),
        ("import sqlalchemy.orm as orm", "imports sqlalchemy.orm"),
        ("from app.models import Packet", "imports app.models"),
        ("from app import models", "imports app.models"),
        ("from app.services.station import TxDisabled", "imports app.services.station"),
        ("from app.services import aprs", "imports app.services"),
        ("import app.api.schemas", "imports app.api.schemas"),
        ("from app.core.db import utcnow", "imports app.core.db"),
        ("from app.plugins.base import Plugin", "imports app.plugins.base"),
        ("from app.plugins import base", "imports app.plugins.base"),
        ("from app.plugins._heard import radios", "imports app.plugins._heard"),
        ("from app.plugins import _queries", "imports app.plugins._queries"),
        ("from . import _store", "imports app.plugins._store"),
        ("from ._helpers import read_path", "imports app.plugins._helpers"),
        ("from .base import Plugin", "imports app.plugins.base"),
        ("def f(self):\n    return self.ctx.station.cfg", "line 13: uses ctx.station"),
        ("def f(ctx):\n    return ctx.station", "line 13: uses ctx.station"),
        ("def f(self):\n    return self.ctx._station.sm", "line 13: uses ctx._station"),
    ):
        assert problem in reaching_in(f"{clean}\n{line}\n"), line


def test_the_context_module_knows_nothing_of_the_database() -> None:
    """All of that is behind _queries.py and _store.py, so base.py reads as the API does."""
    modules = imported(ast.parse((PACKAGE / "base.py").read_text()))
    assert [m for m in modules if is_inside(m, "sqlalchemy", "app.models", "app.api")] == []
    assert "app.plugins._queries" in modules


def test_the_built_in_plugins_keep_to_the_api() -> None:
    """The plugins that ship with the app use nothing an outside plugin could not, and the
    module they shared before the API had those calls is gone."""
    problems = {name: reaching_in((PACKAGE / f"{name}.py").read_text()) for name in BUILT_IN}
    assert {name: found for name, found in problems.items() if found} == {}
    assert not (PACKAGE / "_heard.py").exists()
    # These six are all there is: a new built-in plugin is held to the same.
    modules = {f.stem for f in PACKAGE.glob("*.py") if not f.stem.startswith("_")}
    assert modules - {"base", "manager"} == set(BUILT_IN)


# ----------------------------------------------- the same, while they are running
# The fixture that runs the whole app: start("digiwatch,telegram", DIGIWATCH_...=value).
start = station_watch.start

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def said_of_internals(caplog: pytest.LogCaptureFixture) -> list[str]:
    """What was logged about a plugin reaching into the app."""
    return [rec.getMessage() for rec in caplog.records if "ctx.station" in rec.getMessage()]


async def until_alert(r: Run, kind: str, beginning: str) -> str:
    """The alert of that kind that begins so, once it is on the bell."""
    found: list[str] = []

    async def raised() -> bool:
        found[:] = [text for text in await r.alerts(kind) if text.startswith(beginning)]
        return bool(found)

    await eventually(raised)
    return found[0]


async def answer_to(r: Run, text: str, **how: Any) -> dict[str, Any]:
    """Someone writes that in the Telegram chat: what the bridge answers to it."""
    asked = r.fake.say(CHAT, text, **how)

    async def answered() -> bool:
        return any(post["reply_to"] == asked for post in r.fake.sent)

    await eventually(answered)
    return next(post for post in r.fake.sent if post["reply_to"] == asked)


async def test_the_built_in_plugins_do_their_work_without_the_apps_internals(
    start: Start, caplog: pytest.LogCaptureFixture
) -> None:
    """The check above reads their source.  This one runs all six in the whole app, has each do
    what it is there for, and then asks whether any of them reached for ctx.station."""
    before = datetime.now(UTC)
    middle = before - timedelta(minutes=90)  # the middle of the three hours the coverage watch judges
    regulars = [f"W3ST{i}" for i in range(10)]
    # First a packet log, a heard log and a station from before, so there is something to read.
    async with start("") as r:
        for back in (1, 2, 3):
            for call in regulars:  # the usual: 40 packets from 10 stations, each heard directly
                await r.log(middle - back * DAY, call, count=4)
        await r.log(before - 4 * DAY, "W3ST0")  # where the log begins
        await r.log(middle, "W3ST0", count=6)  # today: far fewer
        await r.log(middle, "W3ST1", count=4)
        logged = 3 * 40 + 1 + 6 + 4
        month = heard.month_of(before)
        async with r.station.sm() as s:
            for call, relayed, ago in (("W3BIG-1", 500, 0.2 * HOUR), ("W3MID-1", 60, 9 * HOUR)):
                last = before - ago
                s.add(HeardStation(conn=r.conn, month=month, call=call, relayed=relayed, last_heard=last))
            # One degree north of where this station will say it is: 111 km, 69 miles.
            far = {"lat": 41.0, "lon": -75.0, "first_heard": before - 3 * HOUR, "last_heard": middle}
            s.add(Station(name="W3ST1", source="W3ST1", **far))
            await s.commit()

    with caplog.at_level(logging.WARNING, logger="app.plugins"):
        settings = {"COMEBACK_CALLS": "w1aw*", "COMEBACK_AFTER_HOURS": "1", "DIGIWATCH_TOP": "2"}
        async with start(",".join(BUILT_IN), **settings) as r:
            plugins = {name: r.plugin(name) for name in BUILT_IN}  # every one of them is running
            comeback, watch, coverage = plugins["comeback"], plugins["digiwatch"], plugins["coverage"]
            digest, unusual = plugins["digest"], await unusual_ready(r)
            assert unusual.learned >= logged  # it has read the packet log

            # The operator saves settings: a position, a watch list, muted and blocked senders.
            cfg = (await r.client.get("/api/config")).json()
            cfg |= {"beacon_lat": 40.0, "beacon_lon": -75.0, "beacon_enabled": False}
            cfg |= {"watch_calls": "W3ST1", "mute_calls": "K9LOUD*", "block_calls": "K9BAD"}
            assert (await r.client.put("/api/config", json=cfg)).status_code == 200

            async def followed() -> bool:
                return "W3ST1" in comeback.last_heard

            await eventually(followed)

            # What the radio hears reaches all of them as events: a followed callsign asking for
            # far too long a path, a packet through a watched digipeater, a message for us.
            await r.stub.send_path("W1AW-9", POSITION, ["WIDE7-7"])
            await r.stub.send_path("W3ST2", POSITION, ["W3BIG-1*", "WIDE2-1"])
            await r.stub.send("W1AW-7", ":N0TEST-5 :Are you on tonight?{42")
            await until_alert(r, "unusual", "W1AW-9 asks for 7 hops (WIDE7-7)")
            await until_alert(r, "comeback", "W1AW-9 heard for the first time")

            # The digipeater watch: its pick from the heard log, one going silent and coming back.
            await watch.choose()
            assert watch.picked == ["W3BIG-1", "W3MID-1"] and list(watch.down) == ["W3MID-1"]

            async def heard_the_digipeater() -> bool:
                return bool(watch.last_heard["W3BIG-1"] > before and watch.last_radio_packet is not None)

            await eventually(heard_the_digipeater)
            watch.last_heard["W3BIG-1"] = datetime.now(UTC) - 7 * HOUR
            await watch.check()
            await until_alert(r, "digiwatch", "W3BIG-1 has not been heard by your radios for 7 h")
            await r.stub.send_path("W3ST2", ">On the air", ["W3BIG-1*", "WIDE2-1"])
            await until_alert(r, "digiwatch", "W3BIG-1 is back: your radios hear it again after 7 h")

            # The coverage watch: this stretch against the same hours on earlier days.
            await eventually(lambda: connected(r))
            r.station.tncs[r.conn].connected_since = time.time() - 4 * 3600  # long enough to be judged
            now = datetime.now(UTC)
            await coverage.check(now)
            await until_alert(r, "coverage", "TNC is hearing less than usual: ")
            line = (await r.state("coverage"))["status"]["TNC"]
            assert "farthest direct 69 mi (W3ST1)" in line and line.endswith("LOW")

            # The daily digest, composed and sent.
            text, short = await digest.compose(now)
            assert text.splitlines()[0].startswith("📊 N0TEST-5 daily digest")
            assert "Farthest heard directly: W3ST1, 69 mi on TNC" in text
            assert short.startswith("Daily digest: ")
            await digest.send(now)
            await until_alert(r, "digest", "Daily digest: ")
            assert await r.store("digest").get("last_sent") == now.isoformat()

            # The Telegram bridge: what it posts by itself, and the commands that look things up.
            async def posted() -> bool:
                return any(post["text"].startswith("✉️ W1AW-7 → N0TEST-5") for post in r.fake.sent)

            await eventually(posted)
            status = (await answer_to(r, "/status"))["text"].splitlines()
            assert status[:3] == ["N0TEST-5: transmit on", "TNC: connected", "Unread messages: 1"]
            assert status[3:] == ["Muted: K9LOUD*", "Blocked: K9BAD"]
            who = (await answer_to(r, "/who w3st1"))["text"]
            assert who.startswith("W3ST1: heard ") and "at 41.000, -75.000 (69 mi from you)" in who
            assert (await answer_to(r, "/msg w1aw-7 Yes, 8 pm"))["text"] == "📡 To W1AW-7: sending…"
            offered = await answer_to(r, "/who", chat_type="private")  # which station? the recent ones
            assert offered["text"] == "Which station?"
            assert offered["reply_markup"]["keyboard"] == [[{"text": "W1AW-7"}]]
            offered = await answer_to(r, "/unmute", chat_type="private")
            assert offered["reply_markup"]["keyboard"] == [[{"text": "K9LOUD*"}, {"text": "K9BAD"}]]
            assert (await answer_to(r, "/cancel", chat_type="private"))["text"] == "Stopped."

            # A followed callsign that had been silent is heard again.
            await r.stub.send_path("W3ST1", ">On the air", [])
            await until_alert(r, "comeback", "W3ST1 is back after 1 h")

            listed = {p["name"]: p for p in (await r.client.get("/api/plugins")).json()["plugins"]}
            for name in BUILT_IN:
                told = listed[name]
                assert (told["state"], told["errors"], told["last_error"]) == ("running", 0, ""), told
                assert told["events"] > 0 and told["status"], told
                assert told["internals"] is False, name
                assert plugins[name].ctx.internals_used is False, name
    assert said_of_internals(caplog) == []  # nor at shutdown, when some save what they know


async def connected(r: Run) -> bool:
    return bool(r.station.tncs[r.conn].connected)


OLD_STYLE = """
from app.plugins import Plugin


class OldStyle(Plugin):
    name = "oldstyle"
    title = "Written before API 2"
    internet = ""

    async def start(self):
        self.call = self.ctx.station.cfg.mycall  # reaching in, as a plugin once had to
        self.packets = 0

    async def on_packet(self, data):
        self.packets += 1
        self.radios = len(self.ctx.station.tncs)

    def status(self):
        return {"Station": self.ctx.station.mycall, "Call": self.call, "Packets": self.packets}
"""

BY_THE_API = """
from app.plugins import Plugin


class ByTheApi(Plugin):
    name = "bytheapi"
    internet = ""

    async def start(self):
        self.packets = 0

    async def on_packet(self, data):
        self.packets += 1

    def status(self):
        radios = ", ".join(self.ctx.radios().values())
        return {"Station": self.ctx.mycall, "Radios": radios, "Packets": self.packets}
"""


async def test_a_plugin_that_reaches_into_the_app_still_works_and_is_marked(
    start: Start, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """ctx.station stays for plugins written before API 2: such a plugin gets the station as
    it always did, the Plugins page is told, and the log says so once."""
    folder = tmp_path / "no-plugins"  # where the fixture has the app look for the operator's plugins
    folder.mkdir()
    (folder / "oldstyle.py").write_text(OLD_STYLE)
    (folder / "bytheapi.py").write_text(BY_THE_API)
    with caplog.at_level(logging.WARNING, logger="app.plugins"):
        async with start("oldstyle,bytheapi,coverage") as r:
            assert r.app.state.plugins.plugins_dir == folder
            old, new = r.plugin("oldstyle"), r.plugin("bytheapi")
            assert old.ctx.internals_used is True and old.call == "N0TEST-5"  # from its start()
            await r.stub.send("W1AW", POSITION)
            await r.stub.send("W1AW-7", POSITION)

            async def delivered() -> bool:
                return bool(old.packets == 2 and new.packets == 2)

            await eventually(delivered)
            assert old.radios == 1
            listed = {p["name"]: p for p in (await r.client.get("/api/plugins")).json()["plugins"]}
            again = {p["name"]: p for p in (await r.client.get("/api/plugins")).json()["plugins"]}
            assert again == listed
            reaching = listed["oldstyle"]
            assert (reaching["state"], reaching["errors"]) == ("running", 0)
            assert reaching["title"] == "Written before API 2"
            assert reaching["status"] == {"Station": "N0TEST-5", "Call": "N0TEST-5", "Packets": 2}
            assert listed["bytheapi"]["status"] == {"Station": "N0TEST-5", "Radios": "TNC", "Packets": 2}
            # Every plugin found says which it is; only the one that reaches in is marked.
            assert {name for name, p in listed.items() if p["internals"] is True} == {"oldstyle"}
            assert all(p["internals"] is False for name, p in listed.items() if name != "oldstyle")
            assert {"bytheapi", "coverage", "telegram"} <= set(listed)  # running or not
            assert new.ctx.internals_used is False
        # Stopped, it is no longer marked: the mark is about what a running plugin has done.
        stopped = {p["name"]: p for p in r.app.state.plugins.state()["plugins"]}["oldstyle"]
        assert (stopped["state"], stopped["internals"]) == ("off", False)
    # Used at start, on each of two packets and on every look at the Plugins page: said once.
    assert said_of_internals(caplog) == [
        "Plugin oldstyle uses ctx.station, the app's internals; an update can break it. See docs/plugins.md"
    ]
    assert [rec.levelname for rec in caplog.records if "ctx.station" in rec.getMessage()] == ["WARNING"]
