"""The plugin framework: finding plugins, feeding them events, and containing their faults."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.plugins import manager as manager_module
from app.plugins.manager import PluginManager
from tests.api.test_integration import eventually

GOOD = """
from app.plugins import Plugin, PluginError


class Recorder(Plugin):
    name = "recorder"
    title = "Recorder"
    description = "Remembers what it was told."
    internet = ""

    async def start(self):
        if self.ctx.flag("refuse"):
            raise PluginError("told to refuse")
        self.messages, self.others, self.runs = [], [], 0

    async def run(self):
        self.runs += 1
        if self.runs == 1:
            raise RuntimeError("first run fails")

    async def on_message(self, data):
        if data.get("boom"):
            raise ValueError("bad message")
        if self.first_time("message", data["id"]):
            self.messages.append(data["id"])

    async def on_event(self, event, data):
        self.others.append(event)
        await super().on_event(event, data)

    def status(self):
        return {"Greeting": self.ctx.setting("greeting", "none"), "Messages": len(self.messages)}
"""


def make(tmp_path: Path, enabled: str, env: dict[str, str] | None = None) -> PluginManager:
    station: Any = SimpleNamespace(mycall="N0TEST-5", cfg=SimpleNamespace(tncs=[]))
    return PluginManager(station, enabled, str(tmp_path), env or {})


def entry(state: dict[str, Any], name: str) -> dict[str, Any]:
    return next(p for p in state["plugins"] if p["name"] == name)


async def test_finds_plugins_and_runs_only_those_switched_on(tmp_path: Path) -> None:
    (tmp_path / "recorder.py").write_text(GOOD)
    (tmp_path / "_helper.py").write_text("raise RuntimeError('never loaded')")
    (tmp_path / "notes.txt").write_text("not a plugin")
    mgr = make(tmp_path, "")
    await mgr.start()
    state = mgr.state()
    assert state["enabled"] == []
    assert {p["name"] for p in state["plugins"]} == {
        "recorder",
        "telegram",
        "comeback",
        "coverage",
        "digest",
        "digiwatch",
        "unusual",
    }
    # What needs the internet is said for every plugin found, running or not.
    net = {p["name"]: (p["internet"], bool(p["internet_note"])) for p in state["plugins"]}
    assert net == {
        "recorder": ("none", False),
        "telegram": ("required", True),
        "comeback": ("optional", True),
        "coverage": ("none", False),  # the three that watch the station work from its own radios
        "digest": ("none", False),
        "digiwatch": ("none", False),
        "unusual": ("none", False),
    }
    assert entry(state, "telegram")["source"] == "built in" and entry(state, "telegram")["state"] == "off"
    assert entry(state, "recorder")["state"] == "off" and entry(state, "recorder")["title"] == "Recorder"
    mgr.publish("message", {"id": 1})  # nothing running: goes nowhere, harms nothing
    await mgr.stop()


async def test_events_reach_a_plugin_and_its_faults_stay_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module, "RESTART_MIN_S", 0.05)
    (tmp_path / "recorder.py").write_text(GOOD)
    mgr = make(tmp_path, " Recorder ,", {"RECORDER_GREETING": " hello "})
    await mgr.start()
    plugin: Any = mgr.entries["recorder"].plugin
    assert mgr.state()["enabled"] == ["recorder"] and entry(mgr.state(), "recorder")["state"] == "running"

    mgr.publish("message", {"id": 1})
    mgr.publish("message", {"id": 1})  # the same message again (an update): acted on once
    mgr.publish("message", {"id": 2, "boom": True})  # the handler raises
    mgr.publish("station", {"name": "W1AW"})  # no on_station: ignored
    mgr.publish("message", {"id": 3})  # still delivered after the failure
    mgr.publish("status", "not a dict")  # not for plugins

    async def delivered() -> bool:
        return bool(plugin.messages == [1, 3] and plugin.runs == 2)

    await eventually(delivered)
    assert plugin.others == ["message", "message", "message", "station", "message"]
    state = entry(mgr.state(), "recorder")
    assert state["events"] == 5 and state["errors"] == 2 and state["dropped"] == 0
    assert "first run fails" in state["last_error"] or "bad message" in state["last_error"]
    assert state["status"] == {"Greeting": "hello", "Messages": 2}
    await mgr.stop()
    assert entry(mgr.state(), "recorder")["state"] == "off"


async def test_a_plugin_that_cannot_start_is_reported_not_fatal(tmp_path: Path) -> None:
    (tmp_path / "recorder.py").write_text(GOOD)
    (tmp_path / "broken.py").write_text("import nothing_like_this\n")
    (tmp_path / "nameless.py").write_text("from app.plugins import Plugin\nclass X(Plugin):\n    pass\n")
    mgr = make(tmp_path, "recorder,broken,missing", {"RECORDER_REFUSE": "yes"})
    await mgr.start()
    state = mgr.state()
    assert (
        entry(state, "recorder")["state"] == "failed"
        and entry(state, "recorder")["error"] == "told to refuse"
    )
    assert (
        entry(state, "broken")["state"] == "failed"
        and "could not be loaded" in entry(state, "broken")["error"]
    )
    assert entry(state, "missing")["error"] == "no plugin of this name was found"
    assert "nameless" not in {p["name"] for p in state["plugins"]}
    mgr.publish("message", {"id": 1})
    await mgr.stop()


async def test_a_plugin_that_falls_behind_drops_events_instead_of_holding_the_station(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module, "QUEUE_SIZE", 3)
    (tmp_path / "slow.py").write_text(
        "import asyncio\nfrom app.plugins import Plugin\n"
        "class Slow(Plugin):\n    name = 'slow'\n    internet = ''\n"
        "    async def on_packet(self, data):\n        await asyncio.sleep(30)\n"
    )
    mgr = make(tmp_path, "slow")
    await mgr.start()
    for i in range(10):
        mgr.publish("packet", {"id": i})  # returns at once, every time
        await asyncio.sleep(0)
    state = entry(mgr.state(), "slow")
    assert state["dropped"] >= 5 and state["state"] == "running"
    await mgr.stop()


async def test_a_folder_plugin_replaces_a_built_in_of_the_same_name(tmp_path: Path) -> None:
    (tmp_path / "mine.py").write_text(
        "from app.plugins import Plugin\nclass Mine(Plugin):\n"
        "    name = 'telegram'\n    title = 'My own'\n    internet = ''\n"
    )
    mgr = make(tmp_path, "telegram")
    await mgr.start()
    state = entry(mgr.state(), "telegram")
    assert state["title"] == "My own" and state["state"] == "running" and state["source"].endswith("mine.py")
    await mgr.stop()


async def test_the_example_in_the_docs_works(tmp_path: Path) -> None:
    """The plugin printed in docs/plugins.md is real code: load it and use it."""
    doc = (Path(__file__).parents[2] / "docs" / "plugins.md").read_text()
    code = doc.split("```python\n", 1)[1].split("```", 1)[0]
    (tmp_path / "ping.py").write_text(code)
    sent: list[tuple[str, str]] = []

    async def send_message(to: str, text: str, path: Any = None, tx_on: Any = None) -> list[Any]:
        sent.append((to, text))
        return []

    mgr = make(tmp_path, "ping", {"PING_ANSWER": "pong back"})
    mgr.station.send_message = send_message  # type: ignore[method-assign]
    await mgr.start()
    assert entry(mgr.state(), "ping")["state"] == "running"
    message = {"id": 9, "direction": "in", "source": "W1AW", "text": " Ping "}
    mgr.publish("message", message)
    mgr.publish("message", message)  # the same one again: answered once
    mgr.publish("message", {"id": 10, "direction": "ovh", "source": "W3XYZ", "text": "ping"})
    mgr.publish("bulletin", {"id": 1, "local": False, "bln_id": "0", "source": "W1AW", "text": "Net at 8"})

    async def answered() -> bool:
        return bool(entry(mgr.state(), "ping")["events"] == 4)

    await eventually(answered)
    assert sent == [("W1AW", "pong back")]
    assert (
        entry(mgr.state(), "ping")["status"] == {"Answered": 1} and entry(mgr.state(), "ping")["errors"] == 0
    )
    await mgr.stop()


def test_every_built_in_plugin_says_whether_it_uses_the_internet(tmp_path: Path) -> None:
    mgr = make(tmp_path, "")
    mgr.discover()
    assert len(mgr.entries) >= 5
    for found in mgr.entries.values():
        assert found.cls is not None, found.error
        use, note, problem = manager_module.internet_use(found.cls)
        assert problem == "", f"{found.name}: {problem}"
        assert "internet" in vars(found.cls), f"{found.name} must state it in its own class"
        assert use in ("none", "optional", "required")
        assert bool(note) == (use != "none")


async def test_a_plugin_that_does_not_state_its_internet_use_is_not_started(tmp_path: Path) -> None:
    head = "from app.plugins import Plugin\nclass P(Plugin):\n"
    start = "    async def start(self):\n        raise RuntimeError('must never be started')\n"
    (tmp_path / "silent.py").write_text(f"{head}    name = 'silent'\n{start}")
    (tmp_path / "vague.py").write_text(
        f"{head}    name = 'vague'\n    internet = ''\n    internet_required = False\n{start}"
    )
    (tmp_path / "wrong.py").write_text(f"{head}    name = 'wrong'\n    internet = True\n{start}")
    (tmp_path / "odd.py").write_text(
        f"{head}    name = 'odd'\n    internet = 'Gets weather.'\n    internet_required = 'no'\n{start}"
    )
    (tmp_path / "fine.py").write_text(f"{head}    name = 'fine'\n    internet = 'Fetches the weather.'\n")
    mgr = make(tmp_path, "silent,vague,wrong,odd,fine")
    await mgr.start()
    state = mgr.state()
    for name, why in (
        ("silent", "does not say whether it uses the internet"),
        ("vague", "says internet_required = False but not what it uses the internet for"),
        ("wrong", "internet must be text"),
        ("odd", "internet_required must be True or False"),
    ):
        found = entry(state, name)
        assert found["state"] == "failed" and found["error"].startswith(why), found
        assert found["internet"] == "unknown" and found["internet_note"] == ""
    fine = entry(state, "fine")
    assert (fine["state"], fine["internet"], fine["internet_note"]) == (
        "running",
        "required",
        "Fetches the weather.",
    )
    await mgr.stop()
