"""Every database query the plugin API runs (``self.ctx.heard_between`` and the like).

Each function takes the app's session maker and plain values, opens one short session of its
own, and hands back the records of ``_types.py`` or plain data.  No session, model or row ever
leaves this module, and every time handed out is aware UTC.  Apart from the store, which keeps
its own table (``_store.py``), this is the only module of the package that knows the tables and
the shapes the events are sent in.
(A module whose name starts with ``_`` is not looked at for plugins.)
"""

from __future__ import annotations

import asyncio
import fnmatch
import re
from collections.abc import AsyncIterator, Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import schemas
from app.models import Alert, HeardStation, Message, Packet, Station
from app.plugins._helpers import read_path
from app.plugins._types import (
    ConnectionCount,
    HeardEntry,
    HeardSummary,
    LoggedPacket,
    LogRange,
    MessageCounts,
    PacketCounts,
)
from app.services.heard import month_of

Sessions = async_sessionmaker[AsyncSession]

MAX_WINDOW = timedelta(days=7)  # the longest stretch heard_between and packet_counts take
# ... and this much more, so that "the last 7 days" can be asked for: the caller works out the
# start a moment before the end is taken here.
WINDOW_SLACK = timedelta(minutes=1)
IN_CHUNK = 500  # names, callsigns or ids asked for in one statement
THREAD_ABOVE = 2000  # more groups (or names to match) than this are gone through off the event loop
MAX_NEW_STATIONS = 50_000  # the most names new_stations hands out, whatever limit is asked for
CONTACTS_READ = 300  # messages recent_contacts looks back through

_CALL = re.compile(r"[A-Z0-9]{1,9}(-[A-Z0-9]{1,2})?")


def _utc(when: datetime) -> datetime:
    """The same moment as an aware UTC time.  A time without a zone is taken as UTC, as the
    database columns do."""
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def _window(what: str, start: datetime, end: datetime | None) -> tuple[datetime, datetime]:
    """[start, end) with end defaulting to now.  ValueError when it is longer than a week."""
    start, end = _utc(start), _utc(end) if end is not None else datetime.now(UTC)
    if end - start > MAX_WINDOW + WINDOW_SLACK:
        raise ValueError(f"{what} takes at most {MAX_WINDOW.days} days at a time; ask for less, or ask twice")
    return start, end


def _listed(values: Collection[str]) -> Collection[str]:
    """One name given as plain text means that name, not its letters."""
    return [values] if isinstance(values, str) else values


def _clamp(value: int, low: int, high: int) -> int:
    return min(max(value, low), high)


# ------------------------------------------------------------- what was heard
async def heard_between(
    sm: Sessions, mycall: str, connection: str, start: datetime, end: datetime | None = None
) -> HeardSummary:
    """What one connection received from other stations in [start, end)."""
    start, end = _window("heard_between", start, end)
    q = (
        select(Packet.source, Packet.path, func.count())
        .where(
            Packet.direction == "rx",
            Packet.via == connection,
            Packet.ts >= start,
            Packet.ts < end,
        )
        .group_by(Packet.source, Packet.path)
    )
    async with sm() as s:
        groups = (await s.execute(q)).tuples().all()
    # A path is read once for each different (sender, path), not once a packet.
    if len(groups) > THREAD_ABOVE:
        return await asyncio.to_thread(_summary, groups, mycall.upper())
    return _summary(groups, mycall.upper())


def _summary(groups: Sequence[tuple[str, str, int]], mycall: str) -> HeardSummary:
    packets = 0
    stations: set[str] = set()
    direct: set[str] = set()
    for source, path, count in groups:
        call = source.upper()
        if call == mycall:
            continue
        packets += count
        stations.add(call)
        if call not in direct and read_path(source, path or "").direct:
            direct.add(call)
    return HeardSummary(packets, frozenset(stations), frozenset(direct))


async def heard_log(
    sm: Sessions,
    mycall: str,
    radios: Collection[str],
    calls: Collection[str] | None = None,
    *,
    months: int = 2,
    min_relayed: int = 0,
    limit: int = 200,
) -> list[HeardEntry]:
    """The heard log by transmitter, summed over the given radios: most relayed first, then by
    callsign.  With ``calls``, only those and without a limit."""
    ids = sorted(_listed(radios))
    if not ids:
        return []
    relayed = func.sum(HeardStation.relayed)
    q = (
        select(
            HeardStation.call,
            func.sum(HeardStation.direct),
            relayed,
            func.max(HeardStation.last_heard),
        )
        .where(HeardStation.conn.in_(ids), HeardStation.call != mycall)
        .group_by(HeardStation.call)
        .order_by(relayed.desc(), HeardStation.call)
    )
    if months > 0:  # calendar months including this one, as the Heard page counts them
        q = q.where(HeardStation.month >= month_of(datetime.now(UTC)) - (months - 1))
    if min_relayed > 0:
        q = q.having(relayed >= min_relayed)
    if calls is None:
        queries = [q.limit(_clamp(limit, 1, 1000))]
    else:
        wanted = sorted({c.strip().upper() for c in _listed(calls)} - {""})
        queries = [
            q.where(HeardStation.call.in_(wanted[at : at + IN_CHUNK]))
            for at in range(0, len(wanted), IN_CHUNK)
        ]
    found: list[HeardEntry] = []
    async with sm() as s:
        for part in queries:
            for call, direct, relays, when in (await s.execute(part)).tuples():
                found.append(
                    HeardEntry(call, int(direct or 0), int(relays or 0), None if when is None else _utc(when))
                )
    if len(queries) > 1:  # each part came in order; the whole has to be put in order again
        found.sort(key=lambda e: (-e.relayed, e.call))
    return found


async def packet_log(
    sm: Sessions,
    since: datetime,
    *,
    connections: Collection[str] | None = None,
    after_id: int = 0,
    chunk: int = 2000,
    duplicates: bool = False,
) -> AsyncIterator[list[LoggedPacket]]:
    """The received packets from ``since`` on, a chunk at a time in the order they were logged.
    A new short session reads each chunk; none is open while the caller works on one."""
    ids = None if connections is None else sorted(set(_listed(connections)))
    if ids is not None and not ids:
        return
    since, chunk, cursor = _utc(since), _clamp(chunk, 100, 5000), after_id
    while True:
        # The time is asked for on every page: ids and times do not always agree.
        q = select(
            Packet.id,
            Packet.ts,
            Packet.source,
            Packet.dest,
            Packet.path,
            Packet.info,
            Packet.via,
            Packet.duplicate,
        ).where(Packet.id > cursor, Packet.direction == "rx", Packet.ts >= since)
        if not duplicates:
            q = q.where(Packet.duplicate.is_(False))
        if ids is not None:
            q = q.where(Packet.via.in_(ids))
        async with sm() as s:
            rows = (await s.execute(q.order_by(Packet.id).limit(chunk))).tuples().all()
        if not rows:
            return
        cursor = rows[-1][0]
        yield [
            LoggedPacket(pid, _utc(ts), source, dest, path or "", info or "", via or "", bool(duplicate))
            for pid, ts, source, dest, path, info, via, duplicate in rows
        ]


async def packet_counts(
    sm: Sessions, mycall: str, order: Sequence[str], start: datetime, end: datetime | None = None
) -> PacketCounts:
    """Packets received from other stations and packets sent in [start, end).  ``order`` is the
    configured connection ids in the operator's order."""
    start, end = _window("packet_counts", start, end)
    heard = (
        Packet.direction == "rx",
        func.upper(Packet.source) != mycall.upper(),
        Packet.ts >= start,
        Packet.ts < end,
    )
    per_q = select(Packet.via, func.count(), func.count(distinct(Packet.source))).where(*heard)
    async with sm() as s:
        per = (await s.execute(per_q.group_by(Packet.via))).tuples().all()
        stations = (await s.execute(select(func.count(distinct(Packet.source))).where(*heard))).scalar_one()
        sent = (
            await s.execute(
                select(func.count())
                .select_from(Packet)
                .where(Packet.direction == "tx", Packet.ts >= start, Packet.ts < end)
            )
        ).scalar_one()
    # A packet logged with no connection recorded counts under "".
    counts: dict[str, tuple[int, int]] = {}
    for via, packets, calls in per:
        had = counts.get(via or "", (0, 0))
        counts[via or ""] = (had[0] + int(packets), had[1] + int(calls))
    place = {conn: at for at, conn in enumerate(order)}
    # The operator's order; a connection that is no longer configured comes after those.
    ordered = sorted(counts, key=lambda conn: (place.get(conn, len(place)), conn))
    return PacketCounts(
        packets=sum(packets for packets, _ in counts.values()),
        stations=int(stations),
        sent=int(sent),
        by_connection={conn: ConnectionCount(*counts[conn]) for conn in ordered},
    )


async def log_range(sm: Sessions, connections: Collection[str] | None = None) -> LogRange:
    """When the first and the last received packet still in the log were heard."""
    q = select(func.min(Packet.ts), func.max(Packet.ts)).where(Packet.direction == "rx")
    if connections is not None:
        ids = sorted(set(_listed(connections)))
        if not ids:
            return LogRange(None, None)
        q = q.where(Packet.via.in_(ids))
    async with sm() as s:
        oldest, newest = (await s.execute(q)).tuples().one()
    return LogRange(None if oldest is None else _utc(oldest), None if newest is None else _utc(newest))


# ------------------------------------------------------------------- stations
async def positions(sm: Sessions, names: Collection[str]) -> dict[str, tuple[float, float]]:
    """Where the stations, objects and items of these exact names are, for those with a
    position."""
    wanted = sorted(set(_listed(names)))
    found: dict[str, tuple[float, float]] = {}
    if not wanted:
        return found
    async with sm() as s:
        for at in range(0, len(wanted), IN_CHUNK):
            q = select(Station.name, Station.lat, Station.lon).where(
                Station.name.in_(wanted[at : at + IN_CHUNK]),
                Station.lat.is_not(None),
                Station.lon.is_not(None),
            )
            for name, lat, lon in (await s.execute(q)).tuples():
                if lat is not None and lon is not None:
                    found[name] = (lat, lon)
    return found


async def new_stations(
    sm: Sessions, start: datetime, end: datetime | None = None, limit: int = 1000
) -> list[str]:
    """The stations first heard in [start, end), newest first."""
    start = _utc(start)
    q = select(Station.name).where(
        Station.first_heard >= start,
        # Always true for such a row; it lets the index on last_heard keep the search short.
        Station.last_heard >= start,
        Station.kind == "station",
        Station.local.is_not(True),
    )
    if end is not None:
        q = q.where(Station.first_heard < _utc(end))
    # Equal times come out in the order the stations were first stored.
    q = q.order_by(Station.first_heard.desc(), Station.id).limit(_clamp(limit, 1, MAX_NEW_STATIONS))
    async with sm() as s:
        return list((await s.execute(q)).scalars())


async def find_stations(sm: Sessions, patterns: Sequence[str]) -> list[dict[str, Any]]:
    """The stations and objects whose name or sender matches a pattern, in the shape of the
    ``station`` event; with no pattern, all of them."""
    wanted = list(dict.fromkeys(p.strip().upper() for p in patterns if p.strip()))
    async with sm() as s:
        if not wanted:
            rows = (await s.execute(select(Station).order_by(Station.id))).scalars().all()
            return [station_dict(r) for r in rows]
        # Only the names are read first and matched here; then the whole rows of those that
        # match.  The database is not asked to compare them: its capitals are not Python's for
        # every letter (a name written with an eszett matches STRASSE here), and on PostgreSQL
        # they depend on how the database was set up.
        names = (await s.execute(select(Station.id, Station.name, Station.source))).tuples().all()
        if len(names) > THREAD_ABOVE:
            ids = await asyncio.to_thread(_matching, names, wanted)
        else:
            ids = _matching(names, wanted)
        found: list[dict[str, Any]] = []
        for at in range(0, len(ids), IN_CHUNK):
            q = select(Station).where(Station.id.in_(ids[at : at + IN_CHUNK])).order_by(Station.id)
            for row in (await s.execute(q)).scalars():
                if _matches(row.name, row.source, wanted):  # again: it can have changed meanwhile
                    found.append(station_dict(row))
        return found


def _matches(name: str, source: str, wanted: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(n.upper(), p) for p in wanted for n in (name, source) if n)


def _matching(names: Sequence[tuple[int, str, str]], wanted: Sequence[str]) -> list[int]:
    """The ids, lowest first, of the rows whose name or sender matches a pattern."""
    return sorted(row_id for row_id, name, source in names if _matches(name, source, wanted))


# ------------------------------------------------------- messages and alerts
async def message_counts(
    sm: Sessions, start: datetime | None = None, end: datetime | None = None
) -> MessageCounts:
    """Messages to and from this station in [start, end), and how many are unread now."""
    q = select(Message.direction, Message.status, func.count()).where(Message.direction.in_(("in", "out")))
    if start is not None:
        q = q.where(Message.ts >= _utc(start))
    if end is not None:
        q = q.where(Message.ts < _utc(end))
    unread_q = select(func.count()).select_from(Message)
    unread_q = unread_q.where(Message.direction == "in", Message.read.is_(False))
    async with sm() as s:
        groups = (await s.execute(q.group_by(Message.direction, Message.status))).tuples().all()
        unread = (await s.execute(unread_q)).scalar_one()
    return MessageCounts(
        received=sum(count for direction, _, count in groups if direction == "in"),
        sent=sum(count for direction, _, count in groups if direction == "out"),
        unacknowledged=sum(
            count for direction, status, count in groups if direction == "out" and status == "failed"
        ),
        unread=int(unread),
    )


async def recent_contacts(
    sm: Sessions, mycall: str, groups: Collection[str], limit: int = 6, *, incoming_only: bool = False
) -> list[str]:
    """The callsigns messages were last exchanged with (or only received from), newest first."""
    limit = _clamp(limit, 1, 50)
    q = (
        select(Message.direction, Message.source, Message.addressee)
        .where(Message.direction.in_(("in",) if incoming_only else ("in", "out")))
        .order_by(Message.ts.desc())
        .limit(CONTACTS_READ)
    )
    async with sm() as s:
        rows = (await s.execute(q)).tuples().all()
    calls: list[str] = []
    for direction, source, addressee in rows:
        call = (addressee if direction == "out" else source).upper()
        known = call in calls or call == mycall or call in groups
        if _CALL.fullmatch(call) and not known:
            calls.append(call)
            if len(calls) >= limit:
                break
    return calls


async def alert_counts(sm: Sessions, start: datetime, end: datetime | None = None) -> dict[str, int]:
    """{alert kind: how many} raised in [start, end), most frequent first, then by kind."""
    q = select(Alert.kind, func.count()).where(Alert.ts >= _utc(start))
    if end is not None:
        q = q.where(Alert.ts < _utc(end))
    q = q.group_by(Alert.kind).order_by(func.count().desc(), Alert.kind)
    async with sm() as s:
        return {kind: int(count) for kind, count in (await s.execute(q)).tuples()}


# ---------------------------------------------------------- the event shapes
def station_dict(row: Station) -> dict[str, Any]:
    """A station as the ``station`` event carries it."""
    return schemas.StationOut.model_validate(row).model_dump(mode="json")


def message_dict(row: Message) -> dict[str, Any]:
    """A message as the ``message`` event carries it."""
    return schemas.MessageOut.model_validate(row).model_dump(mode="json")
