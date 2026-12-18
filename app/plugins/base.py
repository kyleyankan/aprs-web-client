"""What a plugin is, and what the app hands it to work with."""

from __future__ import annotations

import logging
import re
from collections import OrderedDict
from collections.abc import AsyncIterator, Collection, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from app.plugins import _queries
from app.plugins._helpers import AprsError
from app.plugins._store import PluginStore
from app.plugins._types import (
    Connection,
    HeardEntry,
    HeardSummary,
    LoggedPacket,
    LogRange,
    MessageCounts,
    PacketCounts,
)

if TYPE_CHECKING:
    from app.services.station import AprsStation

log = logging.getLogger(__name__)

_TRUE = {"1", "true", "yes", "on"}
# The addressees the Messages page accepts (app/api/schemas.py CALL_PATTERN), upper-cased.
_ADDRESSEE = re.compile(r"[A-Z0-9-]{1,9}")
_REMEMBER = 2000  # how many keys Plugin.first_time keeps


class PluginError(RuntimeError):
    """Raise from ``start`` to stay switched off; the text is shown on the Plugins page."""


class PluginContext:
    """A plugin's way into the app: its settings, what the station is doing now, what was
    heard, messages and alerts, and a small store that outlasts a restart (``store``).

    The calls that are not awaited read what the app holds in memory and are fine for every
    packet.  The awaited ones ask the database: use them when something needs to be known,
    not for every packet.  Every time handed out is an aware UTC datetime.

    ``station`` is not one of these calls: see there.
    """

    store: PluginStore

    def __init__(self, name: str, station: AprsStation, env: Mapping[str, str]) -> None:
        self.name = name
        self._station = station
        self.log = logging.getLogger(f"app.plugins.{name}")
        self._env = env
        self.internals_used = False  # True once the plugin has reached for ``station``
        # Making the store reads nothing; its first use does.
        self.store = PluginStore(name, lambda: self._station.sm)

    @property
    def station(self) -> Any:
        """``self.ctx.station`` is not part of the plugin API.  It is the app's own running
        station object, kept only so plugins written before API 2 keep working.  Anything
        reached through it (its settings object, database sessions, the models, the services)
        can change or disappear in any release without notice, and it hands a plugin the whole
        database.  None of the built-in plugins uses it.  If what you need is missing from the
        calls here, ask for it to be added rather than reaching in.

        The first use is logged once, and the Plugins page marks the plugin."""
        if not self.internals_used:
            self.internals_used = True
            log.warning(
                "Plugin %s uses ctx.station, the app's internals; an update can break it. "
                "See docs/plugins.md",
                self.name,
            )
        return self._station

    # ---------------------------------------------------------------- settings
    def setting(self, key: str, default: str = "") -> str:
        """A setting of this plugin: the environment variable ``<PLUGIN NAME>_<KEY>``, so
        ``setting("chat_id")`` in the plugin ``telegram`` reads ``TELEGRAM_CHAT_ID``."""
        return self._env.get(f"{self.name}_{key}".upper(), default).strip()

    def flag(self, key: str, default: bool = False) -> bool:
        value = self.setting(key)
        return value.lower() in _TRUE if value else default

    # -------------------------------------------------------- your station now
    @property
    def mycall(self) -> str:
        return self._station.mycall

    def my_position(self) -> tuple[float, float] | None:
        """Where this station is, as set in Settings: (latitude, longitude), or None when no
        position is set.  It can change while the app runs, so ask each time."""
        return self._station.location()

    def transmit_state(self) -> Literal["on", "paused", "off"]:
        """ "on": the station can transmit.  "paused": the operator's TX switch is off.
        "off": no callsign is set.  When both apply it is "paused"."""
        if self._station.tx_paused:
            return "paused"
        return "on" if self._station.tx_configured else "off"

    def connections(self) -> list[Connection]:
        """Every configured connection, in the operator's order, and how it is doing now."""
        station = self._station
        clients = getattr(station, "tncs", {})
        health = getattr(station, "health", ())
        out = []
        for t in station.cfg.tncs:  # read each time: saving the settings replaces cfg whole
            c = clients.get(t.id)
            up = c is not None and bool(c.connected)
            # The clients keep the time as time.time().
            started = c.connected_since if c is not None and up else None
            since = datetime.fromtimestamp(started, UTC) if started else None
            warning = next((str(w["text"]) for w in health if w.get("conn") == t.id), None)
            out.append(Connection(t.id, t.name, t.kind == "kiss", t.enabled, up, since, warning))
        return out

    def radios(self) -> dict[str, str]:
        """The radio connections that are switched on: id -> name, in the operator's order.
        APRS-IS is not a radio."""
        return {t.id: t.name for t in self._station.cfg.tncs if t.kind == "kiss" and t.enabled}

    def connection_names(self, via: str | None) -> str:
        """ "tnc1,is1" as the names the operator gave those connections: "VHF, APRS-IS"."""
        names = {t.id: t.name for t in self._station.cfg.tncs}
        return ", ".join(names.get(i, i) for i in (via or "").split(",") if i)

    def warnings(self) -> list[str]:
        """The trouble the app shows in its header now (a quiet radio, nobody repeating you), as
        texts.  Empty when all is well."""
        return [str(w["text"]) for w in getattr(self._station, "health", ())]

    def watch_calls(self) -> list[str]:
        """The operator's watch list from Settings: upper-case patterns (``*`` is a wildcard) in
        the order written."""
        return [p for p in self._station.cfg.watch_calls.splitlines() if p]

    def mute_calls(self) -> list[str]:
        """The operator's list of muted senders, as ``watch_calls`` gives the watch list."""
        return [p for p in self._station.cfg.mute_calls.splitlines() if p]

    def block_calls(self) -> list[str]:
        """The operator's list of blocked senders, as ``watch_calls`` gives the watch list."""
        return [p for p in self._station.cfg.block_calls.splitlines() if p]

    def is_muted(self, call: str) -> bool:
        """Has the operator muted or blocked this callsign?  A plugin that passes messages on
        should leave these out."""
        return self._station.is_muted(call)

    async def set_quiet(self, call: str, how: str) -> None:
        """Mute a callsign ("mute"), block it ("block"), or take it off both lists ("none"), as
        the buttons on a conversation do.  ``*`` is a wildcard.  Raises ValueError for a bad
        pattern."""
        await self._station.set_quiet(call, how)

    async def add_aprsis_filter(self, terms: str) -> None:
        """Ask the APRS-IS connections for more than their usual area, in APRS-IS filter
        terms such as ``b/W1AW-11/N0CALL*``.  This replaces what the plugin asked for before
        (empty asks for nothing extra), and the connections log in again when it changes."""
        await self._station.set_is_filter_extra(self.name, terms)

    # ---------------------------------------------------------- what was heard
    async def heard_between(
        self, connection: str, start: datetime, end: datetime | None = None
    ) -> HeardSummary:
        """What one connection received from other stations in [start, end); ``end`` is now
        unless given.  ``packets`` counts that connection's own copy of every packet,
        ``stations`` are the senders, ``direct`` those heard straight from the sender with no
        digipeater.  This station's own packets are left out.  Raises ValueError for more than
        7 days at a time."""
        return await _queries.heard_between(self._station.sm, self.mycall, connection, start, end)

    async def heard_log(
        self,
        calls: Collection[str] | None = None,
        *,
        months: int = 2,
        min_relayed: int = 0,
        limit: int = 200,
    ) -> list[HeardEntry]:
        """The heard log by transmitter, summed over the radios that are switched on: most
        relayed first, then by callsign.  ``months`` counts calendar months (UTC) including this
        one; 0 means everything kept.  With ``calls``: only those callsigns, without a limit.
        Radios only, never APRS-IS, and up to about two minutes behind the packet log."""
        return await _queries.heard_log(
            self._station.sm,
            self.mycall,
            sorted(self.radios()),
            calls,
            months=months,
            min_relayed=min_relayed,
            limit=limit,
        )

    async def packet_log(
        self,
        since: datetime,
        *,
        connections: Collection[str] | None = None,
        after_id: int = 0,
        chunk: int = 2000,
        duplicates: bool = False,
    ) -> AsyncIterator[list[LoggedPacket]]:
        """The received packets from ``since`` on, in lists of at most ``chunk`` and in the
        order they were logged: ``async for batch in self.ctx.packet_log(since): ...``.
        ``connections`` limits it to those connection ids (None: all).  The second copy of a
        packet two connections heard is left out unless ``duplicates`` is True.  ``after_id``
        carries on after a packet already read.  Do heavy work on a batch in
        ``asyncio.to_thread``."""
        batches = _queries.packet_log(
            self._station.sm,
            since,
            connections=connections,
            after_id=after_id,
            chunk=chunk,
            duplicates=duplicates,
        )
        async for batch in batches:
            yield batch

    async def packet_counts(self, start: datetime, end: datetime | None = None) -> PacketCounts:
        """How many packets were received from other stations (each connection's copy counted),
        from how many senders, and how many this station sent, in [start, end); also by
        connection, in the operator's order.  Meant for a report now and then, not for every
        packet.  Raises ValueError for more than 7 days at a time."""
        order = [t.id for t in self._station.cfg.tncs]
        return await _queries.packet_counts(self._station.sm, self.mycall, order, start, end)

    async def log_range(self, connections: Collection[str] | None = None) -> LogRange:
        """When the first and the last received packet still in the log were heard, for the
        given connection ids or for all.  Both are None when there is none."""
        return await _queries.log_range(self._station.sm, connections)

    async def positions(self, names: Collection[str]) -> dict[str, tuple[float, float]]:
        """{name: (latitude, longitude)} for those of the given exact names (stations, objects,
        items) the app has a position for."""
        return await _queries.positions(self._station.sm, names)

    async def new_stations(
        self, start: datetime, end: datetime | None = None, limit: int = 1000
    ) -> list[str]:
        """The stations (not objects or items) first heard in [start, end), newest first: at
        most ``limit`` of them, which can be raised as far as 50,000."""
        return await _queries.new_stations(self._station.sm, start, end, limit)

    async def find_stations(self, *patterns: str) -> list[dict[str, Any]]:
        """The stations and objects the app knows whose name or sender matches a pattern
        (``*`` stands for anything; capitals don't matter), in the shape of the ``station``
        event.  With no pattern: all of them."""
        return await _queries.find_stations(self._station.sm, patterns)

    # ----------------------------------------------------- messages and alerts
    async def message_counts(
        self, start: datetime | None = None, end: datetime | None = None
    ) -> MessageCounts:
        """Messages to and from this station in [start, end) (no start: all that are kept),
        how many of the sent ones were never acknowledged, and how many incoming ones are
        unread right now."""
        return await _queries.message_counts(self._station.sm, start, end)

    async def recent_contacts(self, limit: int = 6, *, incoming_only: bool = False) -> list[str]:
        """The callsigns messages were most recently exchanged with, newest first; with
        ``incoming_only`` only stations that wrote to this one.  Never this station itself or a
        message group."""
        return await _queries.recent_contacts(
            self._station.sm, self.mycall, self._station.cfg.groups, limit, incoming_only=incoming_only
        )

    async def alert_counts(self, start: datetime, end: datetime | None = None) -> dict[str, int]:
        """{alert kind: how many} raised in [start, end), most frequent first.  The operator can
        clear alerts at any time, so this is for reporting, not for a plugin's own memory."""
        return await _queries.alert_counts(self._station.sm, start, end)

    async def alert(self, station: str, text: str, kind: str = "", detail: str = "") -> dict[str, Any]:
        """Put an alert on the bell in the header.  ``station`` is the callsign a click on it
        opens; ``kind`` is a short label (at most 12 characters), the plugin's name unless
        given.  Other plugins see it as an ``alert`` event."""
        return await self._station.raise_alert(kind or self.name, station, text, detail)

    async def send_message(
        self, to: str, text: str, path: str | None = None, tx_on: str | None = None
    ) -> list[dict[str, Any]]:
        """Send an APRS message exactly as the Messages page does: queued, retried until it is
        acknowledged, and split into several when it is long.  Returns the queued messages in
        the shape of the ``message`` event.  Raises ``TxDisabled`` while transmit is paused or
        no callsign is set, and ``AprsError`` for empty text or an addressee that is not 1 to 9
        letters, digits or hyphens (what the Messages page accepts); nothing is queued then.
        A connection that is down raises nothing: the message waits and is tried again."""
        to = to.strip().upper()
        if not 1 <= len(to) <= 9:
            raise AprsError("addressee must be 1-9 characters")
        if not _ADDRESSEE.fullmatch(to):
            raise AprsError("addressee must be letters, digits and hyphens only")
        sent = await self._station.send_message(to, text, path, tx_on)
        return [_queries.message_dict(m) for m in sent]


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
