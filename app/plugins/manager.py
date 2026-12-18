"""Finds plugins, runs the ones switched on, and keeps a faulty one from hurting the station."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.util
import logging
import os
import pkgutil
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dotenv import dotenv_values

from app.plugins.base import Plugin, PluginContext, PluginError

if TYPE_CHECKING:
    from app.services.station import AprsStation

log = logging.getLogger(__name__)

QUEUE_SIZE = 1000  # events waiting for one plugin; more than this are dropped and counted
HANDLER_TIMEOUT_S = 60.0  # one event handler may take this long
RESTART_MIN_S, RESTART_MAX_S = 5.0, 300.0  # pause before a failed run() is started again
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_NOT_PLUGINS = {"base", "manager"}


def plugin_env(env_file: str = ".env") -> dict[str, str]:
    """Where plugin settings come from: the environment, then the ``.env`` file for a run
    outside Docker (inside it, Compose has already put the file into the environment)."""
    from_file = {k: v for k, v in dotenv_values(env_file).items() if v is not None}
    return {**from_file, **os.environ}


@dataclass
class _Entry:
    """One plugin that was found, running or not."""

    name: str
    cls: type[Plugin] | None
    source: str  # "built in" or the file it came from
    state: str = "off"  # off | running | failed
    error: str = ""
    plugin: Plugin | None = None
    queue: asyncio.Queue[tuple[str, dict[str, Any]]] = field(
        default_factory=lambda: asyncio.Queue(QUEUE_SIZE)
    )
    tasks: list[asyncio.Task[None]] = field(default_factory=list)
    events: int = 0
    dropped: int = 0
    errors: int = 0
    last_error: str = ""


class PluginManager:
    def __init__(
        self,
        station: AprsStation,
        enabled: str,
        plugins_dir: str,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.station = station
        self.enabled = [n.strip().lower() for n in enabled.split(",") if n.strip()]
        self.plugins_dir = Path(plugins_dir) if plugins_dir else None
        self.env = dict(env if env is not None else plugin_env())
        self.entries: dict[str, _Entry] = {}

    # ------------------------------------------------------------- discovery
    def discover(self) -> None:
        """Fill ``entries`` with every plugin that ships with the app or sits in the plugins
        folder.  A folder plugin replaces a built-in one of the same name."""
        import app.plugins as package

        for info in pkgutil.iter_modules(package.__path__):
            if info.name in _NOT_PLUGINS or info.name.startswith("_"):
                continue
            self._collect(
                lambda n=info.name: importlib.import_module(f"app.plugins.{n}"), info.name, "built in"
            )
        if self.plugins_dir is None or not self.plugins_dir.is_dir():
            return
        for path in sorted(self.plugins_dir.iterdir()):
            target = path / "__init__.py" if path.is_dir() else path
            if path.name.startswith(("_", ".")) or target.suffix != ".py" or not target.is_file():
                continue
            self._collect(lambda t=target, s=path.stem: _load_file(t, s), path.stem, str(path))

    def _collect(self, load: Any, module: str, source: str) -> None:
        try:
            mod = load()
        except Exception as exc:  # a broken plugin file must not stop the app
            log.exception("Plugin file %s could not be loaded", source)
            self.entries[module] = _Entry(module, None, source, "failed", f"could not be loaded: {exc}")
            return
        for obj in vars(mod).values():
            if not (isinstance(obj, type) and issubclass(obj, Plugin) and obj is not Plugin):
                continue
            if obj.__module__ != mod.__name__:
                continue  # imported into the file, not defined in it
            if not _NAME.match(obj.name or ""):
                log.warning("Plugin class %s in %s has no usable name; skipped", obj.__name__, source)
                continue
            if obj.name in self.entries and self.entries[obj.name].cls is not None:
                log.info(
                    "Plugin %s from %s replaces the one from %s",
                    obj.name,
                    source,
                    self.entries[obj.name].source,
                )
            self.entries[obj.name] = _Entry(obj.name, obj, source)

    # ------------------------------------------------------------------ life
    async def start(self) -> None:
        self.discover()
        for name in self.enabled:
            entry = self.entries.get(name)
            if entry is None:
                self.entries[name] = _Entry(name, None, "", "failed", "no plugin of this name was found")
                log.warning("PLUGINS names %r, but no such plugin was found", name)
                continue
            if entry.cls is not None:
                problem = internet_use(entry.cls)[2]
                if problem:  # an operator must be able to tell what works with no internet
                    entry.state, entry.error = "failed", problem
                    log.warning("Plugin %s is off: %s", entry.name, problem)
                    continue
                await self._start(entry)
        running = [e.name for e in self.entries.values() if e.state == "running"]
        if self.enabled:
            log.info("Plugins running: %s", ", ".join(running) or "none")

    async def _start(self, entry: _Entry) -> None:
        assert entry.cls is not None
        try:
            plugin = entry.cls(PluginContext(entry.name, self.station, self.env))
            await plugin.start()
        except PluginError as exc:
            entry.state, entry.error = "failed", str(exc)
            log.warning("Plugin %s is off: %s", entry.name, exc)
            return
        except Exception as exc:
            entry.state, entry.error = "failed", f"failed to start: {exc}"
            log.exception("Plugin %s failed to start", entry.name)
            return
        entry.plugin, entry.state = plugin, "running"
        entry.tasks.append(asyncio.create_task(self._deliver(entry), name=f"plugin-{entry.name}-events"))
        if type(plugin).run is not Plugin.run:
            entry.tasks.append(asyncio.create_task(self._supervise(entry), name=f"plugin-{entry.name}-run"))

    async def stop(self) -> None:
        for entry in self.entries.values():
            for task in entry.tasks:
                task.cancel()
            for task in entry.tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            entry.tasks.clear()
            if entry.plugin is not None:
                try:
                    await asyncio.wait_for(entry.plugin.stop(), 10)
                except Exception:
                    log.exception("Plugin %s failed to stop cleanly", entry.name)
                entry.plugin, entry.state = None, "off"

    # ---------------------------------------------------------------- events
    def publish(self, event: str, data: Any) -> None:
        """Hand one live event to every running plugin.  Never waits and never raises: this
        is called from the station's own packet handling."""
        if not isinstance(data, dict):
            return
        if event == "config":
            data = _without_passcodes(data)
        for entry in self.entries.values():
            if entry.plugin is None:
                continue
            try:
                entry.queue.put_nowait((event, data))
            except asyncio.QueueFull:
                entry.dropped += 1
                if entry.dropped == 1:
                    log.warning("Plugin %s is not keeping up; events are being dropped", entry.name)

    async def _deliver(self, entry: _Entry) -> None:
        plugin = entry.plugin
        assert plugin is not None
        while True:
            event, data = await entry.queue.get()
            entry.events += 1
            try:
                await asyncio.wait_for(plugin.on_event(event, data), HANDLER_TIMEOUT_S)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._failed(entry, f"on {event}: {_describe(exc)}")
                log.exception("Plugin %s failed handling a %s event", entry.name, event)

    async def _supervise(self, entry: _Entry) -> None:
        plugin = entry.plugin
        assert plugin is not None
        pause = RESTART_MIN_S
        while True:
            started = asyncio.get_running_loop().time()
            try:
                await plugin.run()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._failed(entry, f"run: {_describe(exc)}")
                log.exception("Plugin %s stopped running; starting it again in %.0f s", entry.name, pause)
            if asyncio.get_running_loop().time() - started > RESTART_MAX_S:
                pause = RESTART_MIN_S  # it ran fine for a while: this is a fresh failure
            await asyncio.sleep(pause)
            pause = min(pause * 2, RESTART_MAX_S)

    @staticmethod
    def _failed(entry: _Entry, text: str) -> None:
        entry.errors += 1
        entry.last_error = text[:300]

    # ----------------------------------------------------------------- state
    def state(self) -> dict[str, Any]:
        """For the Plugins page and ``GET /api/plugins``."""
        out = []
        for entry in sorted(self.entries.values(), key=lambda e: (e.state == "off", e.name)):
            cls = entry.cls
            details: dict[str, Any] = {}
            if entry.plugin is not None:
                try:
                    details = dict(entry.plugin.status())
                except Exception as exc:
                    details = {"status": f"unavailable: {_describe(exc)}"}
            out.append(
                {
                    "name": entry.name,
                    "title": (cls.title if cls else "") or entry.name,
                    "description": cls.description if cls else "",
                    # "required", "optional" or "" (none), and what it is used for.
                    "internet": internet_use(cls)[0] if cls else "",
                    "internet_note": internet_use(cls)[1] if cls else "",
                    "source": entry.source,
                    "enabled": entry.name in self.enabled,
                    "state": entry.state,
                    "error": entry.error,
                    "events": entry.events,
                    "dropped": entry.dropped,
                    "errors": entry.errors,
                    "last_error": entry.last_error,
                    # True when it reaches into the app through ctx.station, outside the API.
                    "internals": _uses_internals(entry.plugin),
                    "status": {str(k): v for k, v in details.items()},
                }
            )
        return {"enabled": self.enabled, "dir": str(self.plugins_dir or ""), "plugins": out}


def internet_use(cls: type[Plugin]) -> tuple[str, str, str]:
    """What a plugin class says about the internet: its use ("none", "optional", "required",
    or "unknown" when it does not say properly), the sentence on what it uses it for, and what
    is wrong with the statement ("" when it is in order)."""
    what, required = cls.internet, cls.internet_required
    if what is None:
        return (
            "unknown",
            "",
            'does not say whether it uses the internet: give the class internet = "" for none, '
            "or a sentence on what it uses it for",
        )
    if not isinstance(what, str):
        return "unknown", "", 'internet must be text: "" for none, or a sentence on what it is used for'
    if not isinstance(required, bool):
        return "unknown", "", "internet_required must be True or False"
    note = what.strip()
    if not note:
        if required is False:
            return (
                "unknown",
                "",
                "says internet_required = False but not what it uses the internet for: "
                "fill in internet, or drop internet_required",
            )
        return "none", "", ""
    return ("required" if required else "optional"), note, ""


def _uses_internals(plugin: Plugin | None) -> bool:
    """Has this running plugin used ``ctx.station``?  False for one that is not running."""
    return bool(getattr(getattr(plugin, "ctx", None), "internals_used", False))


def _without_passcodes(data: dict[str, Any]) -> dict[str, Any]:
    """A copy of a ``config`` event for plugins, with no APRS-IS passcode in it.  The event
    itself, which the Settings page gets, is left as it is."""
    tncs = data.get("tncs")
    if not isinstance(tncs, list):
        return data
    kept = [{k: v for k, v in t.items() if k != "passcode"} if isinstance(t, dict) else t for t in tncs]
    return {**data, "tncs": kept}


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _load_file(path: Path, stem: str) -> Any:
    name = f"aprs_user_plugins.{stem}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{path} is not a Python module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module
