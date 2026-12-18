"""docs/plugins.md against the code: everything in the plugin API is described there, nothing is
described that does not exist, and the second example is real code that runs in the whole app.
(The first example is run in test_manager.py.)"""

import ast
import asyncio
import dataclasses
import inspect
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import app.plugins as api
from app.models import PluginData
from app.plugins import PluginContext, PluginStore, _queries, _store
from tests.api.test_integration import IsStub, eventually
from tests.plugins import test_station_watch as station_watch
from tests.plugins.test_station_watch import Run, Start

# The fixture that runs the whole app: start("reach").
start = station_watch.start

DOC = Path(__file__).parents[2] / "docs" / "plugins.md"
HOME = (40.0, -75.0)  # where the station in the test is
NEAR = "!4007.40N/07525.93W-Test"  # 24 miles from there
FAR = "!4107.40N/07725.93W-Test"  # 149 miles from there, the other way
# As it comes from APRS-IS: an iGate a continent away heard this station directly.
GATED = "N0TEST-7>APRS,qAR,N0TEST-10:!4807.40N/01125.93E-Test"


def guide() -> str:
    """The part of the page written for plugin authors: "Writing a plugin", to the end."""
    text = DOC.read_text()
    assert text.count("\n## Writing a plugin\n") == 1
    section = text.split("\n## Writing a plugin\n")[1]
    assert "\n## " not in section, "Writing a plugin is expected to be the last section of the page"
    return section


def part(title: str) -> str:
    """One part of the guide: from its heading to the next heading of the same depth."""
    text = guide()
    assert text.count(f"\n### {title}\n") == 1, title
    return text.split(f"\n### {title}\n")[1].split("\n### ")[0]


def pieces(text: str) -> list[str]:
    """Every piece of code in a text: what is fenced, and what is between backticks in a line."""
    fenced = re.findall(r"```[a-z]*\n(.*?)```", text, re.DOTALL)
    rest = re.sub(r"```[a-z]*\n.*?```", "", text, flags=re.DOTALL)
    return fenced + re.findall(r"`([^`]+)`", rest)


def words(text: str) -> set[str]:
    """Every name that appears in the code of a text."""
    return {word for piece in pieces(text) for word in re.findall(r"[A-Za-z_]\w*", piece)}


def public(cls: type) -> dict[str, Any]:
    """What a class defines for others to use: its methods and its values, by name."""
    return {
        name: member
        for name, member in vars(cls).items()
        if not name.startswith("_") and (inspect.isfunction(member) or isinstance(member, property))
    }


def examples() -> list[str]:
    return re.findall(r"```python\n(.*?)```", guide(), re.DOTALL)


# ------------------------------------------------- everything is described
def test_everything_a_plugin_can_import_is_described() -> None:
    described = words(part("What the app gives a plugin"))  # not merely named in the changes
    assert [name for name in api.__all__ if name not in described] == []


def test_every_call_of_the_context_and_the_store_has_a_line_in_a_table() -> None:
    tables = part("What the app gives a plugin")
    calls = public(PluginContext)
    assert {"setting", "mycall", "heard_between", "send_message", "station"} <= set(calls)
    # The first cell of a row shows the call.  station is the one that is not in the tables: it
    # is not part of the API, and "Older plugins" says so.
    lines = [name for name in calls if name != "station"]
    assert [n for n in lines if not re.search(rf"^\| `[^|]*\bctx\.{n}\b", tables, re.MULTILINE)] == []
    kept = public(PluginStore)
    assert set(kept) == {"get", "set", "delete", "keys"}
    assert [n for n in kept if not re.search(rf"^\| `[^|]*\bctx\.store\.{n}\(", tables, re.MULTILINE)] == []
    assert not re.search(r"\bctx\.station\b", tables)
    older = " ".join(part("Older plugins").split())
    assert "`self.ctx.station` is not part of the plugin API" in older
    for inside in ("app.models", "app.services", "app.api", "sqlalchemy"):
        assert f"`{inside}`" in older


def test_every_field_of_every_record_is_named_in_its_row() -> None:
    text = guide()
    records = [name for name in api.__all__ if dataclasses.is_dataclass(getattr(api, name))]
    assert len(records) == 11
    for name in records:
        rows = re.findall(rf"^\| `{name}` \|(.*)\|$", text, re.MULTILINE)
        assert len(rows) == 1, f"{name} needs one row in the table of records"
        fields = [f.name for f in dataclasses.fields(getattr(api, name))]
        # All of them, and in the order the record has them.
        assert [word for word in re.findall(r"`(\w+)`", rows[0]) if word in fields] == fields, name


# ------------------------------------------ nothing is described that is not there
def test_the_docs_name_no_call_that_does_not_exist() -> None:
    text = DOC.read_text()  # the whole page, the built-in plugins' sections included
    station: Any = SimpleNamespace(mycall="N0TEST-5", cfg=SimpleNamespace(tncs=[]))
    there = {name for name in dir(PluginContext("demo", station, {})) if not name.startswith("_")}
    named = set(re.findall(r"\bctx\.([A-Za-z_]\w*)", text))
    assert len(named) >= 30
    assert sorted(named - there) == []
    stored = set(re.findall(r"\bctx\.store\.([A-Za-z_]\w*)", text))
    assert sorted(stored - set(public(PluginStore))) == []
    # What an example or a sentence imports from app.plugins is exported by it.
    imported = {
        name.strip()
        for line in re.findall(r"from app\.plugins import ([^\n`]+)", text)
        for name in line.split(",")
    }
    assert {"Plugin", "PluginError", "distance_km"} <= imported
    assert sorted(imported - set(api.__all__)) == []


def test_the_docs_await_what_is_awaited_and_nothing_else() -> None:
    calls = public(PluginContext)
    seen: set[str] = set()
    for piece in pieces(DOC.read_text()):
        for found in re.finditer(r"\bself\.ctx\.(\w+)\(", piece):
            name, before = found.group(1), piece[: found.start()]
            assert name in calls, name
            seen.add(name)
            if inspect.isasyncgenfunction(calls[name]):
                assert re.search(r"async for \w+ in $", before), f"{name} is read with async for"
            else:
                awaited = before.endswith("await ")
                assert awaited == inspect.iscoroutinefunction(calls[name]), f"{name}: await or not?"
        for found in re.finditer(r"\bself\.ctx\.store\.(\w+)\(", piece):
            assert piece[: found.start()].endswith("await "), f"store.{found.group(1)} is awaited"
    # Every call is shown in the form it is used in, not only named.
    assert seen == {name for name, member in calls.items() if inspect.isfunction(member)}


def test_the_limits_the_docs_give_are_the_ones_in_the_code() -> None:
    text = " ".join(guide().split())
    for said in (
        f"At most {_queries.MAX_WINDOW.days} days at a time",
        f"`limit` can be raised as far as {_queries.MAX_NEW_STATIONS:,}",
        f"{_store.MAX_KEYS} keys per plugin",
        f"{_store.MAX_VALUE:,} characters per value",
        f"{_store.MAX_TOTAL:,} characters for all of one plugin's values",
        f"`MAX_MESSAGE_TEXT` ({api.MAX_MESSAGE_TEXT})",
        f"`KM_PER_MILE` is {api.KM_PER_MILE}",
        f"now `{api.API_VERSION}`",
        "DELETE FROM plugin_data WHERE plugin = '<name>'",
    ):
        assert said in text, said
    assert text.count(f"At most {_queries.MAX_WINDOW.days} days at a time") == 2  # both calls say it
    assert PluginData.__tablename__ == "plugin_data"


# ------------------------------------------------------- the second example
def test_the_second_example_uses_what_it_is_there_to_show_and_only_the_api() -> None:
    assert len(examples()) == 2
    code = examples()[1]
    for shown in (
        "self.ctx.radios()",
        "await self.ctx.heard_between(",
        "self.ctx.my_position()",
        "distance_km(",
        "await self.ctx.store.get(",
        "await self.ctx.store.set(",
    ):
        assert shown in code, shown
    modules: set[str] = set()
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("station", "_station")  # never the app's internals
        elif isinstance(node, ast.Import):
            modules |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            modules.add(node.module or "")
            if node.module == "app.plugins":
                assert {alias.name for alias in node.names} <= set(api.__all__)
    assert modules == {"asyncio", "datetime", "app.plugins"}


async def settle(r: Run, internet: IsStub) -> asyncio.Server:
    """Give the station a position of its own and an APRS-IS connection next to its radio, as
    the Settings page does."""
    server = await asyncio.start_server(internet.handle, "127.0.0.1", 0)
    aprs_is = {
        "id": "is1",
        "kind": "aprsis",
        "name": "APRS-IS",
        "host": "127.0.0.1",
        "port": server.sockets[0].getsockname()[1],
        "passcode": "12345",
        "filter": "r/40/-75/50",
    }
    cfg = (await r.client.get("/api/config")).json()
    cfg |= {"tncs": [cfg["tncs"][0], aprs_is], "beacon_lat": HOME[0], "beacon_lon": HOME[1]}
    answer = await r.client.put("/api/config", json=cfg | {"beacon_enabled": False})
    assert answer.status_code == 200, answer.text
    await asyncio.wait_for(internet.ready.wait(), 5)

    async def connected() -> bool:
        return bool(r.station.tncs[r.conn].connected)

    await eventually(connected)
    return server


async def stored(r: Run) -> Any:
    """What the example has in its store, read from the database anew."""
    return await PluginContext("reach", r.station, {}).store.get("best")


def watch(plugin: Any) -> list[str]:
    """The senders of the packets the plugin has finished with, in order, as they come."""
    done: list[str] = []
    handle = plugin.on_packet

    async def on_packet(data: dict[str, Any]) -> None:
        await handle(data)
        done.append(data["source"])

    plugin.on_packet = on_packet
    return done


async def test_the_second_example_in_the_docs_works(start: Start, tmp_path: Path) -> None:
    """Loaded as a plugin of the operator's own in the whole app, fed packets through the radio,
    and started a second time on the same database."""
    folder = tmp_path / "no-plugins"  # where the app started by the fixture looks for plugins
    folder.mkdir()
    (folder / "reach.py").write_text(examples()[1])

    async with start("reach") as r:
        reach = r.plugin("reach")
        done = watch(reach)
        hour = f"{r.station.cfg.tncs[0].name}, last hour"

        async def counted() -> bool:
            return bool(reach.hour)

        await eventually(counted)  # its background job asked what the radio heard
        state = await r.state("reach")
        assert state["source"].endswith("reach.py") and state["internet"] == "none"
        assert state["status"] == {
            "Farthest heard directly": "nobody yet",
            hour: "0 packets, 0 of 0 stations direct",
        }
        assert reach.best is None and await stored(r) is None

        # With no position set for this station, a packet heard directly tells it nothing.
        await r.stub.send_path("W3ABC", FAR, [])

        async def seen() -> bool:
            return done == ["W3ABC"]

        await eventually(seen)
        assert reach.best is None
        internet = IsStub()
        server = await settle(r, internet)
        # Heard directly, but by somebody else's radio: the copy came in from APRS-IS.
        await internet.send(GATED)

        async def gated() -> bool:
            return done == ["W3ABC", "N0TEST-7"]

        await eventually(gated)
        assert reach.best is None
        # Through a digipeater from far away, then straight from a station that is nearer: only
        # the second was heard directly.
        await r.stub.send("W3XYZ", FAR)
        await r.stub.send_path("W1AW", NEAR, [])

        async def both() -> bool:
            return done == ["W3ABC", "N0TEST-7", "W3XYZ", "W1AW"]

        await eventually(both)
        assert reach.best == {"call": "W1AW", "km": pytest.approx(39.3, abs=0.2)}
        assert await stored(r) == reach.best  # saved as soon as it changed
        await reach.count()
        state = await r.state("reach")
        assert state["status"] == {
            "Farthest heard directly": "W1AW, 24 mi",
            hour: "3 packets, 2 of 3 stations direct",
        }
        assert state["state"] == "running" and state["errors"] == 0 and state["dropped"] == 0
        assert state.get("internals", False) is False
        first = reach.best
        server.close()

    async with start("reach") as r:
        reach = r.plugin("reach")
        done = watch(reach)
        # What it stored is there again, before any packet is heard.
        assert reach.best == first == await stored(r)
        assert (await r.state("reach"))["status"]["Farthest heard directly"] == "W1AW, 24 mi"
        # It goes on from there: a nearer station changes nothing, a farther one takes its place.
        await r.stub.send_path("W3ABC", "!4002.00N/07503.00W-Test", [])

        async def nearer() -> bool:
            return done == ["W3ABC"]

        await eventually(nearer)
        assert reach.best == first == await stored(r)
        await r.stub.send_path("W3XYZ", FAR, [])

        async def farther() -> bool:
            return done == ["W3ABC", "W3XYZ"]

        await eventually(farther)
        assert reach.best["call"] == "W3XYZ"
        assert await stored(r) == {"call": "W3XYZ", "km": pytest.approx(240.4, abs=0.2)}
        state = await r.state("reach")
        assert state["status"]["Farthest heard directly"] == "W3XYZ, 149 mi"
        assert state["state"] == "running" and state["errors"] == 0
