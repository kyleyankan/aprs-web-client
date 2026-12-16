"""What a plugin is, and what the app hands it to work with."""

from __future__ import annotations

import fnmatch
import logging
from collections import OrderedDict
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, ClassVar

from sqlalchemy import select

from app.api import schemas
from app.models import Station

if TYPE_CHECKING:
    from app.services.station import AprsStation

_TRUE = {"1", "true", "yes", "on"}
_REMEMBER = 2000  # how many keys Plugin.first_time keeps


class PluginError(RuntimeError):
    """Raise from ``start`` to stay switched off; the text is shown on the Plugins page."""


class PluginContext:
    """A plugin's way into the app.

    ``station`` is the whole running station for anything not covered here; it is the app's
    own internals, so it can change between versions.
    """

    def __init__(self, name: str, station: AprsStation, env: Mapping[str, str]) -> None:
        self.name = name
        self.station = station
        self.log = logging.getLogger(f"app.plugins.{name}")
        self._env = env

    # ---------------------------------------------------------------- settings
    def setting(self, key: str, default: str = "") -> str:
        """A setting of this plugin: the environment variable ``<PLUGIN NAME>_<KEY>``, so
        ``setting("chat_id")`` in the plugin ``telegram`` reads ``TELEGRAM_CHAT_ID``."""
        return self._env.get(f"{self.name}_{key}".upper(), default).strip()

    def flag(self, key: str, default: bool = False) -> bool:
        value = self.setting(key)
        return value.lower() in _TRUE if value else default

    # ----------------------------------------------------------------- station
    @property
    def mycall(self) -> str:
        return self.station.mycall

    def connection_names(self, via: str | None) -> str:
        """ "tnc1,is1" as the names the operator gave those connections: "VHF, APRS-IS"."""
        names = {t.id: t.name for t in self.station.cfg.tncs}
        return ", ".join(names.get(i, i) for i in (via or "").split(",") if i)

    async def find_stations(self, *patterns: str) -> list[dict[str, Any]]:
        """The stations and objects the app knows whose name or sender matches a pattern
        (``*`` stands for anything; capitals don't matter), in the shape of the ``station``
        event.  With no pattern: all of them."""
        wanted = [p.strip().upper() for p in patterns if p.strip()]
        async with self.station.sm() as s:
            rows = (await s.execute(select(Station))).scalars().all()
            return [
                schemas.StationOut.model_validate(r).model_dump(mode="json")
                for r in rows
                if not wanted
                or any(fnmatch.fnmatchcase(n.upper(), p) for p in wanted for n in (r.name, r.source) if n)
            ]

    def is_muted(self, call: str) -> bool:
        """Has the operator muted or blocked this callsign?  A plugin that passes messages on
        should leave these out."""
        return self.station.is_muted(call)

    async def set_quiet(self, call: str, how: str) -> None:
        """Mute a callsign ("mute"), block it ("block"), or take it off both lists ("none"), as
        the buttons on a conversation do.  ``*`` is a wildcard.  Raises ValueError for a bad
        pattern."""
        await self.station.set_quiet(call, how)

    async def alert(self, station: str, text: str, kind: str = "", detail: str = "") -> dict[str, Any]:
        """Put an alert on the bell in the header.  ``station`` is the callsign a click on it
        opens; ``kind`` is a short label (at most 12 characters), the plugin's name unless
        given.  Other plugins see it as an ``alert`` event."""
        return await self.station.raise_alert(kind or self.name, station, text, detail)

    async def add_aprsis_filter(self, terms: str) -> None:
        """Ask the APRS-IS connections for more than their usual area, in APRS-IS filter
        terms such as ``b/W1AW-11/N0CALL*``.  This replaces what the plugin asked for before
        (empty asks for nothing extra), and the connections log in again when it changes."""
        await self.station.set_is_filter_extra(self.name, terms)

    async def send_message(
        self, to: str, text: str, path: str | None = None, tx_on: str | None = None
    ) -> list[dict[str, Any]]:
        """Send an APRS message exactly as the Messages page does: queued, retried until it is
        acknowledged, and split into several when it is long.  Returns the queued messages in
        the shape of the ``message`` event.  Raises ``TxDisabled`` while transmit is off and
        ``AprsError`` for text or a callsign that can't be sent."""
        sent = await self.station.send_message(to, text, path, tx_on)
        return [schemas.MessageOut.model_validate(m).model_dump(mode="json") for m in sent]


class Plugin:
    """Subclass this.  Every method is optional.

    ``name`` is the plugin's id: it is what goes in ``PLUGINS=`` and the prefix of its settings.
    """

    name: ClassVar[str] = ""
    title: ClassVar[str] = ""
    description: ClassVar[str] = ""
    # Every plugin must say whether it uses the internet: a sentence on what for, or "" for
    # none.  The Plugins page shows it, so the operator of an off-grid station knows what will
    # not work.  A plugin that does not say is not started.
    internet: ClassVar[str | None] = None
    # False when the plugin still does part of its job without the internet: the page then
    # says "uses internet" instead of "needs internet".  Only for a plugin that uses it.
    internet_required: ClassVar[bool] = True

    def __init__(self, ctx: PluginContext) -> None:
        self.ctx = ctx
        self.log = ctx.log
        self._seen: OrderedDict[tuple[str, Any], None] = OrderedDict()

    async def start(self) -> None:
        """Called once when the app starts.  Check settings here; keep it quick, and leave
        anything that waits on the network to ``run``."""

    async def run(self) -> None:
        """A background job for the life of the app, such as polling a service.  If it fails
        it is started again after a pause; returning ends it."""

    async def stop(self) -> None:
        """Called once when the app shuts down, after ``run`` has been cancelled."""

    async def on_event(self, event: str, data: dict[str, Any]) -> None:
        """Every live event the app produces, the same ones the web page gets.  By default
        this calls ``on_<event>(data)`` when the plugin has such a method: ``on_message``,
        ``on_bulletin``, ``on_station``, ``on_packet``, ``on_alert``, ``on_status`` and so on.

        Events arrive one at a time, in order, and a slow handler only holds up this plugin.
        Treat ``data`` as read-only: other plugins get the same object."""
        handler = getattr(self, f"on_{event}", None)
        if handler is not None:
            await handler(data)

    def status(self) -> dict[str, Any]:
        """A few facts for the Plugins page: {"label": value}.  Never put secrets in it."""
        return {}

    def first_time(self, kind: str, ident: Any) -> bool:
        """True the first time it is asked about (kind, ident), False after.  Events such as
        ``message`` repeat when the thing changes (a message is acknowledged, or heard on a
        second radio): use this to act once.  Remembers the last couple of thousand."""
        key = (kind, ident)
        if key in self._seen:
            return False
        self._seen[key] = None
        while len(self._seen) > _REMEMBER:
            self._seen.popitem(last=False)
        return True
