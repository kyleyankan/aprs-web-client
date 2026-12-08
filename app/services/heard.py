"""What each radio really hears: which transmitters, from where, and which ones it misses.

Every packet is logged with the connection it arrived on, and that log holds the evidence:

* A copy that came in on a radio was *heard*.  The transmitter heard is the last digipeater to
  name itself in the path (``A>APRS,D1*`` was D1's transmission, not A's), or the sender when
  nothing in the path is marked as used.
* A copy from APRS-IS that an iGate took off the air proves that the sender, and every
  digipeater named in its path, transmitted.  A radio of the same band that has no copy from
  that transmitter *missed* it.

Counts are kept per radio and calendar month, by transmitter (the Heard list) and by map square
of 0.01 degrees, about 1 km (the Heard from layer), so they outlive the packet log.

What this cannot know: a digipeater that left only an alias (``WIDE1*``) is nobody in particular;
a third-party packet does not say who put it on the air; and APRS-IS does not say which band a
packet was on, so that is worked out from the device that sent it, the iGate that heard it and
what your own radios have heard from that station before (see ``_bands``).
"""

from __future__ import annotations

import asyncio
import bisect
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AppSetting, HeardCell, HeardStation, Packet, Station
from app.services import aprs, devices
from app.services.links import RF_GATED
from app.services.packet_info import haversine_km, is_alias

CELLS_PER_DEGREE = 100
GROUP_S = 60.0  # copies of one transmission (direct, relayed, from the internet) arrive within this
REPEAT_S = 300.0  # the same packet again from APRS-IS alone this soon is a late copy, not news
SETTLE_S = 90.0  # how long to wait for every copy before judging a packet
LOOKBACK_S = 300.0
LISTENING_S = 2 * 3600.0  # a radio "was working" if it heard anything in this long before
SLICE_MIN_S = 120.0
SLICE_MAX_S = 1800.0
OWN_SITE_KM = 0.3
MARK_KEY = "heard_until"
RELAYS_KEY = "heard_relays_from"  # set once the log from before relayed distances were kept is read
STEPS = (1, 2, 5, 10, 20, 50, 100)  # squares per side that the map may ask to have merged
MAX_CELLS = 20_000
RINGS_KM = (5, 10, 20, 40, 80)
NEVER_HEARD_MIN = 3
# A relayed packet came in over at most this many stretches (the sender and three digipeaters),
# each no longer than the radio can believably hear.  Further than that is a wrong position.
RELAY_LEGS = 4
COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")

_Q_RE = re.compile(r"^q[A-Za-z]{2}$")
# A digipeater that named itself: a callsign, not a tactical alias or a state path such as PA2-1.
_CALL_RE = re.compile(r"^[A-Z0-9]{1,3}\d[A-Z]{1,4}(-[A-Z0-9]{1,2})?$")


# ----------------------------------------------------------------- reading
@dataclass(frozen=True, slots=True)
class Row:
    """The columns of one logged packet that matter here."""

    ts: datetime
    source: str
    dest: str
    path: str
    info: str
    ptype: str
    via: str


@dataclass(frozen=True, slots=True)
class Route:
    senders: tuple[str, ...]  # everyone the path shows put this packet on the air, in order
    last: str | None  # whose transmission the receiver picked up; None if it gave no callsign
    igate: str | None  # for a copy from APRS-IS: the iGate that heard it
    radio: bool  # False: this copy shows no radio hop at all
    relayed: bool = False  # a digipeater passed this copy on, whether or not it gave its name


def route(source: str, path: str) -> Route:
    """Read a stored path: who transmitted the packet, and who the receiver heard it from."""
    parts = [p for p in path.split(",") if p]
    igate: str | None = None
    q_at = next((i for i, p in enumerate(parts) if _Q_RE.match(p)), -1)
    if q_at >= 0:
        if parts[q_at] not in RF_GATED or q_at + 1 >= len(parts):
            return Route((), None, None, False)
        igate = parts[q_at + 1].rstrip("*").upper()
        parts = parts[:q_at]
    if any(p.rstrip("*").upper().startswith("TCP") for p in parts):
        return Route((), None, igate, False)
    src = source.upper()
    last_used = max((i for i, p in enumerate(parts) if p.endswith("*")), default=-1)
    used = [p.rstrip("*").upper() for p in parts[: last_used + 1]]
    named = [c for c in used if _CALL_RE.match(c) and not is_alias(c)]
    last: str | None = src
    if used:
        tail = used[-1]
        if tail in named:
            last = tail
        elif len(used) >= 2 and used[-2] in named and is_alias(tail) and "-" not in tail:
            last = used[-2]  # "D1,WIDE1*": D1 put its callsign in and used the alias up
        else:
            last = None
    return Route(tuple(dict.fromkeys([src, *named])), last, igate, True, bool(used))


@dataclass(slots=True)
class Event:
    """One transmission, pieced together from every copy of it in the log."""

    ts: datetime
    source: str
    dest: str
    position: tuple[float, float] | None = None  # where the sender said it was, in this packet
    senders: set[str] = field(default_factory=set)
    heard: dict[str, set[str]] = field(default_factory=dict)  # radio id -> who it heard it from
    igates: set[str] = field(default_factory=set)
    repeat: bool = False  # the same packet was seen a few minutes before


def _position(r: Row) -> tuple[float, float] | None:
    pos = aprs.parse(r.source, r.dest, [], r.info).position
    if pos is None or not (-90 <= pos.lat <= 90 and -180 <= pos.lon <= 180):
        return None
    if abs(pos.lat) < 0.01 and abs(pos.lon) < 0.01:
        return None  # 0, 0: a GPS without a fix
    return (pos.lat, pos.lon)


def collect(rows: Sequence[Row], radios: Collection[str]) -> list[Event]:
    """Group logged packets (oldest first) into transmissions and note the evidence for each.
    Copies that show no radio hop (heard only over the internet) are left out."""
    events: list[Event] = []
    latest: dict[tuple[str, str], Event] = {}
    for r in rows:
        if not r.source or r.info.startswith("}"):
            continue  # third-party: the log does not say who transmitted it
        on = [v for v in r.via.split(",") if v in radios]
        rt = route(r.source, r.path)
        if not on and not (rt.radio and rt.igate):
            continue
        key = (r.source, r.info)
        e = latest.get(key)
        age = (r.ts - e.ts).total_seconds() if e is not None else None
        if e is None or age is None or age > GROUP_S:
            e = Event(
                ts=r.ts, source=r.source.upper(), dest=r.dest, repeat=age is not None and age <= REPEAT_S
            )
            if r.ptype == "position":
                e.position = _position(r)
            latest[key] = e
            events.append(e)
        if rt.radio:
            e.senders.update(rt.senders)
        for conn in on:
            got = e.heard.setdefault(conn, set())
            if rt.radio and rt.last:
                got.add(rt.last)
        if rt.igate and not on:
            e.igates.add(rt.igate)
    return events


# ---------------------------------------------------------------- counting
def month_of(ts: datetime) -> int:
    t = ts.astimezone(UTC)
    return t.year * 12 + t.month - 1


def cell_of(lat: float, lon: float) -> tuple[int, int]:
    """The map square a place is in, counted from 90 S and 180 W so the numbers are never negative."""
    n = CELLS_PER_DEGREE
    return (min(180 * n - 1, math.floor((lat + 90) * n)), min(360 * n - 1, math.floor((lon + 180) * n)))


@dataclass(slots=True)
class StationCount:
    direct: int = 0
    relayed: int = 0
    missed: int = 0
    first_heard: datetime | None = None
    last_heard: datetime | None = None
    last_missed: datetime | None = None
    lat: float | None = None
    lon: float | None = None
    far_km: float | None = None
    relay_far_km: float | None = None


@dataclass(slots=True)
class CellCount:
    heard: int = 0
    missed: int = 0
    last_heard: datetime | None = None
    last_call: str | None = None


@dataclass
class Counts:
    stations: dict[tuple[str, int, str], StationCount] = field(default_factory=dict)
    cells: dict[tuple[str, int, int, int], CellCount] = field(default_factory=dict)

    def add_heard(
        self,
        conn: str,
        ts: datetime,
        call: str,
        where: tuple[float, float] | None,
        *,
        own_packet: bool,
        me: tuple[float, float] | None,
    ) -> None:
        month = month_of(ts)
        st = self.stations.setdefault((conn, month, call[:16]), StationCount())
        if own_packet:
            st.direct += 1
        else:
            st.relayed += 1
        st.first_heard = min(st.first_heard or ts, ts)
        st.last_heard = max(st.last_heard or ts, ts)
        if where is None:
            return
        st.lat, st.lon = where
        if me is not None:
            st.far_km = max(st.far_km or 0.0, haversine_km(me[0], me[1], where[0], where[1]))
        cell = self.cells.setdefault((conn, month, *cell_of(*where)), CellCount())
        cell.heard += 1
        if cell.last_heard is None or ts >= cell.last_heard:
            cell.last_heard, cell.last_call = ts, call[:16]

    def add_missed(self, conn: str, ts: datetime, call: str, where: tuple[float, float]) -> None:
        month = month_of(ts)
        st = self.stations.setdefault((conn, month, call[:16]), StationCount())
        st.missed += 1
        st.last_missed = max(st.last_missed or ts, ts)
        st.lat, st.lon = where
        self.cells.setdefault((conn, month, *cell_of(*where)), CellCount()).missed += 1


@dataclass
class State:
    """What the tracker has learned so far and carries from one run to the next."""

    heard_by: dict[str, set[str]] = field(default_factory=dict)  # callsign -> radios that heard it
    igates: dict[str, list[int]] = field(default_factory=dict)  # iGate -> [LoRa, other] packets gated
    loaded: bool = False

    def lora_igate(self, call: str) -> bool:
        lora, other = self.igates.get(call, (0, 0))
        return lora >= 2 and lora > other


def _bands(e: Event, radios: Mapping[str, str], state: State, lora: bool) -> set[str]:
    """Which kind of radio could have received this transmission.  Your own radios are the best
    evidence: one that heard a copy settles it, and so does one that has heard the sender
    before.  Failing that, a LoRa device or a LoRa iGate means LoRa, and the rest is packet."""
    now = {radios[c] for c in e.heard if c in radios}
    if now:
        return now
    before = {radios[c] for c in state.heard_by.get(e.source, ()) if c in radios}
    if before:
        return before
    if lora or any(state.lora_igate(g) for g in e.igates):
        return {"lora"}
    return {"packet"}


def _listening(times: Sequence[float], ts: float) -> bool:
    """Did this radio hear anything at all in the two hours up to ``ts``?  A radio that is
    switched off or deaf misses everything, which says nothing about where it can hear."""
    i = bisect.bisect_right(times, ts + GROUP_S)
    return i > 0 and times[i - 1] > ts - LISTENING_S


def tally(
    events: Sequence[Event],
    *,
    start: datetime,
    end: datetime,
    radios: Mapping[str, str],
    mycall: str,
    me: tuple[float, float] | None,
    fixed: Mapping[str, tuple[float, float]],
    listening: Mapping[str, Sequence[float]],
    state: State,
) -> Counts:
    """Count what each radio heard and missed among the transmissions that began in
    [start, end).  ``radios``: connection id -> band.  ``fixed``: where stations that do not
    move are.  ``listening``: for each radio, the times it heard anything, oldest first."""
    counts = Counts()
    mine = mycall.upper()
    base = mine.split("-")[0]
    for e in events:
        if not start <= e.ts < end:
            continue
        lora = devices.is_lora(e.dest)
        if e.dest.upper().startswith("AP"):  # Mic-E puts a position there, which says nothing
            for g in e.igates:
                state.igates.setdefault(g, [0, 0])[0 if lora else 1] += 1
        senders = e.senders - {mine}
        if not senders:
            continue
        bands = _bands(e, radios, state, lora)
        late_copy = e.repeat and not e.heard
        ts = e.ts.timestamp()
        for conn, band in radios.items():
            got = e.heard.get(conn, set())
            could = band in bands and not late_copy and _listening(listening.get(conn, ()), ts)
            for call in senders:
                where = e.position if call == e.source and e.position else fixed.get(call)
                if call in got:
                    counts.add_heard(conn, e.ts, call, where, own_packet=call == e.source, me=me)
                    state.heard_by.setdefault(call, set()).add(conn)
                elif could and where is not None and not _own_site(call, where, base, me):
                    counts.add_missed(conn, e.ts, call, where)
    if len(state.igates) > 5000:
        state.igates.clear()
    return counts


def note_relays(
    counts: Counts,
    rows: Sequence[Row],
    *,
    radios: Collection[str],
    mycall: str,
    me: tuple[float, float] | None,
    fixed: Mapping[str, tuple[float, float]],
    start: datetime | None = None,
    end: datetime | None = None,
) -> None:
    """How far a packet had come when a radio received it from a digipeater: the distance to the
    station that sent it, kept with that station (the digipeater's own counts say where the
    radio heard it from).  Any digipeater counts, named in the path or not."""
    if me is None:
        return
    mine = mycall.upper()
    for r in rows:
        if (start is not None and r.ts < start) or (end is not None and r.ts >= end):
            continue
        src = r.source.upper()
        if not src or src == mine or r.info.startswith("}"):
            continue
        on = [v for v in r.via.split(",") if v in radios]
        if not on or not route(r.source, r.path).relayed:
            continue
        where = (_position(r) if r.ptype == "position" else None) or fixed.get(src)
        if where is None:
            continue
        km = haversine_km(me[0], me[1], where[0], where[1])
        for conn in on:
            st = counts.stations.setdefault((conn, month_of(r.ts), src[:16]), StationCount())
            st.relay_far_km = max(st.relay_far_km or 0.0, km)


def _own_site(call: str, where: tuple[float, float], base: str, me: tuple[float, float] | None) -> bool:
    """A station with your callsign at your own location is your own transmitter, and a radio
    cannot hear itself: its packets are not "missed"."""
    if me is None or call.split("-")[0] != base:
        return False
    return haversine_km(me[0], me[1], where[0], where[1]) < OWN_SITE_KM


# ------------------------------------------------------------- the database
async def advance(
    s: AsyncSession,
    state: State,
    *,
    now: datetime,
    radios: Mapping[str, str],
    mycall: str,
    me: tuple[float, float] | None,
) -> bool:
    """Work through the next stretch of the packet log and add it to the counts.  Returns True
    while more of the log is waiting (after an update the first runs cover the whole log)."""
    mark = await s.get(AppSetting, MARK_KEY)
    limit = now - timedelta(seconds=SETTLE_S)
    if mark is None:
        oldest = (await s.execute(select(func.min(Packet.ts)).where(Packet.direction == "rx"))).scalar()
        start = min(oldest, limit) if oldest is not None else limit
        mark = AppSetting(key=MARK_KEY, value=start.isoformat())
        s.add(mark)
        s.add(AppSetting(key=RELAYS_KEY, value=start.isoformat()))  # nothing was counted before this
    else:
        start = datetime.fromisoformat(mark.value)
        if radios and me is not None and await s.get(AppSetting, RELAYS_KEY) is None:
            await _relays_before(s, start, radios=set(radios), mycall=mycall, me=me)
            s.add(AppSetting(key=RELAYS_KEY, value=start.isoformat()))
    end = min(start + timedelta(seconds=SLICE_MAX_S), limit)
    if not radios:
        mark.value = max(start, limit).isoformat()  # nothing to track: do not let a backlog build
        await s.commit()
        return False
    if (end - start).total_seconds() < SLICE_MIN_S:
        await s.commit()
        return False
    res = await s.execute(
        select(Packet.ts, Packet.source, Packet.dest, Packet.path, Packet.info, Packet.ptype, Packet.via)
        .where(
            Packet.direction == "rx",
            Packet.ts >= start - timedelta(seconds=LOOKBACK_S),
            Packet.ts < end + timedelta(seconds=GROUP_S),
        )
        .order_by(Packet.ts, Packet.id)
    )
    rows = [
        Row(ts, src, dest, path or "", info or "", ptype or "", via or "")
        for ts, src, dest, path, info, ptype, via in res.tuples()
    ]
    if not any(r.ts >= start for r in rows) and end < limit:
        # A gap in the log (the app was off): go straight to where it picks up again.
        nxt = (
            await s.execute(select(func.min(Packet.ts)).where(Packet.direction == "rx", Packet.ts >= end))
        ).scalar()
        mark.value = (min(nxt, limit) if nxt is not None else limit).isoformat()
        await s.commit()
        return nxt is not None
    events = await asyncio.to_thread(collect, rows, set(radios))
    wanted = {c for e in events if start <= e.ts < end for c in e.senders}
    # A relayed copy can arrive in the stretch after the one its transmission began in.
    wanted |= {
        r.source.upper()
        for r in rows
        if start <= r.ts < end and "*" in r.path and any(v in radios for v in r.via.split(","))
    }
    fixed = await _fixed(s, wanted)
    listening: dict[str, list[float]] = {c: [] for c in radios}
    times = await s.execute(
        select(Packet.via, Packet.ts)
        .where(
            Packet.direction == "rx",
            Packet.via.in_(list(radios)),
            Packet.ts >= start - timedelta(seconds=LISTENING_S),
            Packet.ts < end + timedelta(seconds=GROUP_S),
        )
        .order_by(Packet.ts)
    )
    for via, ts in times.tuples():
        if via in listening:
            listening[via].append(ts.timestamp())
    if not state.loaded:
        known = await s.execute(
            select(HeardStation.call, HeardStation.conn)
            .where(or_(HeardStation.direct > 0, HeardStation.relayed > 0))
            .distinct()
        )
        for call, conn in known.tuples():
            state.heard_by.setdefault(call, set()).add(conn)
        state.loaded = True
    counts = tally(
        events,
        start=start,
        end=end,
        radios=radios,
        mycall=mycall,
        me=me,
        fixed=fixed,
        listening=listening,
        state=state,
    )
    note_relays(counts, rows, radios=set(radios), mycall=mycall, me=me, fixed=fixed, start=start, end=end)
    await _store(s, counts)
    mark.value = end.isoformat()
    await s.commit()
    return end < limit - timedelta(seconds=SLICE_MIN_S)


async def _fixed(s: AsyncSession, calls: Collection[str]) -> dict[str, tuple[float, float]]:
    """Where the stations among ``calls`` that do not move are."""
    wanted = sorted(calls)
    fixed: dict[str, tuple[float, float]] = {}
    for at in range(0, len(wanted), 500):
        found = await s.execute(
            select(Station.name, Station.lat, Station.lon).where(
                Station.name.in_(wanted[at : at + 500]),
                Station.kind == "station",
                Station.lat.is_not(None),
                Station.lon.is_not(None),
                or_(Station.speed_knots.is_(None), Station.speed_knots < 1),
            )
        )
        for name, lat, lon in found.tuples():
            if lat is not None and lon is not None and (abs(lat) >= 0.01 or abs(lon) >= 0.01):
                fixed[name.upper()] = (lat, lon)
    return fixed


async def _relays_before(
    s: AsyncSession, until: datetime, *, radios: Collection[str], mycall: str, me: tuple[float, float]
) -> None:
    """Once, after the update that began keeping how far relayed packets come: read it from the
    part of the packet log that was counted before."""
    res = await s.execute(
        select(Packet.ts, Packet.source, Packet.dest, Packet.path, Packet.info, Packet.ptype, Packet.via)
        .where(
            Packet.direction == "rx",
            Packet.ts < until,
            Packet.path.contains("*", autoescape=True),
            or_(*[Packet.via.contains(c, autoescape=True) for c in sorted(radios)]),
        )
        .order_by(Packet.ts, Packet.id)
    )
    rows = [
        Row(ts, src, dest, path or "", info or "", ptype or "", via or "")
        for ts, src, dest, path, info, ptype, via in res.tuples()
    ]
    fixed = await _fixed(s, {r.source.upper() for r in rows})
    counts = Counts()
    await asyncio.to_thread(note_relays, counts, rows, radios=radios, mycall=mycall, me=me, fixed=fixed)
    await _store(s, counts)


def _later(a: datetime | None, b: datetime | None) -> datetime | None:
    return b if a is None else a if b is None else max(a, b)


async def _store(s: AsyncSession, counts: Counts) -> None:
    if counts.stations:
        conns = sorted({k[0] for k in counts.stations})
        months = sorted({k[1] for k in counts.stations})
        calls = sorted({k[2] for k in counts.stations})
        have: dict[tuple[str, int, str], HeardStation] = {}
        for at in range(0, len(calls), 500):
            res = await s.execute(
                select(HeardStation).where(
                    HeardStation.conn.in_(conns),
                    HeardStation.month.in_(months),
                    HeardStation.call.in_(calls[at : at + 500]),
                )
            )
            have |= {(r.conn, r.month, r.call): r for r in res.scalars()}
        for key, n in counts.stations.items():
            row = have.get(key)
            if row is None:
                row = HeardStation(conn=key[0], month=key[1], call=key[2], direct=0, relayed=0, missed=0)
                s.add(row)
            row.direct += n.direct
            row.relayed += n.relayed
            row.missed += n.missed
            if n.first_heard is not None:
                row.first_heard = min(row.first_heard or n.first_heard, n.first_heard)
            row.last_heard = _later(row.last_heard, n.last_heard)
            row.last_missed = _later(row.last_missed, n.last_missed)
            if n.lat is not None and n.lon is not None:
                row.lat, row.lon = n.lat, n.lon
            if n.far_km is not None:
                row.far_km = max(row.far_km or 0.0, n.far_km)
            if n.relay_far_km is not None:
                row.relay_far_km = max(row.relay_far_km or 0.0, n.relay_far_km)
    if counts.cells:
        conns = sorted({k[0] for k in counts.cells})
        months = sorted({k[1] for k in counts.cells})
        lats = sorted({k[2] for k in counts.cells})
        lons = [k[3] for k in counts.cells]
        cells: dict[tuple[str, int, int, int], HeardCell] = {}
        for at in range(0, len(lats), 300):
            res2 = await s.execute(
                select(HeardCell).where(
                    HeardCell.conn.in_(conns),
                    HeardCell.month.in_(months),
                    HeardCell.lat_i.in_(lats[at : at + 300]),
                    HeardCell.lon_i >= min(lons),
                    HeardCell.lon_i <= max(lons),
                )
            )
            cells |= {(r.conn, r.month, r.lat_i, r.lon_i): r for r in res2.scalars()}
        for ckey, c in counts.cells.items():
            cell = cells.get(ckey)
            if cell is None:
                cell = HeardCell(conn=ckey[0], month=ckey[1], lat_i=ckey[2], lon_i=ckey[3], heard=0, missed=0)
                s.add(cell)
            cell.heard += c.heard
            cell.missed += c.missed
            if c.last_heard is not None and (cell.last_heard is None or c.last_heard >= cell.last_heard):
                cell.last_heard, cell.last_call = c.last_heard, c.last_call


async def prune(s: AsyncSession, *, now: datetime, keep_days: int, radios: Collection[str]) -> None:
    """Forget months older than the keeping time, and radios that no longer exist."""
    for model in (HeardStation, HeardCell):
        if keep_days > 0:
            await s.execute(delete(model).where(model.month < month_of(now - timedelta(days=keep_days))))
        await s.execute(delete(model).where(model.conn.not_in(list(radios))))


# ------------------------------------------------------------------ reading
def _since(now: datetime, months: int) -> int | None:
    """``months`` counts calendar months including this one; 0 means everything kept."""
    return None if months <= 0 else month_of(now) - (months - 1)


def bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _iso(ts: datetime | None) -> str | None:
    return ts.isoformat() if ts is not None else None


async def tracked_until(s: AsyncSession) -> datetime | None:
    mark = await s.get(AppSetting, MARK_KEY)
    return datetime.fromisoformat(mark.value) if mark is not None else None


async def summary(
    s: AsyncSession,
    *,
    conn: str,
    months: int,
    now: datetime,
    me: tuple[float, float] | None,
    range_km: float,
) -> dict[str, Any]:
    """The Heard list for one radio: every transmitter it heard, the nearest ones it never
    hears, and how the share of packets heard falls off with distance."""
    since = _since(now, months)
    st_when = [HeardStation.conn == conn] + ([HeardStation.month >= since] if since is not None else [])
    res = await s.execute(
        select(
            HeardStation.call,
            func.sum(HeardStation.direct),
            func.sum(HeardStation.relayed),
            func.sum(HeardStation.missed),
            func.min(HeardStation.first_heard),
            func.max(HeardStation.last_heard),
            func.max(HeardStation.last_missed),
            func.max(HeardStation.far_km),
            func.max(HeardStation.relay_far_km),
        )
        .where(*st_when)
        .group_by(HeardStation.call)
    )
    newest = (
        select(HeardStation.call.label("call"), func.max(HeardStation.month).label("month"))
        .where(*st_when, HeardStation.lat.is_not(None), HeardStation.lon.is_not(None))
        .group_by(HeardStation.call)
        .subquery()
    )
    where_res = await s.execute(
        select(HeardStation.call, HeardStation.lat, HeardStation.lon)
        .join(newest, and_(HeardStation.call == newest.c.call, HeardStation.month == newest.c.month))
        .where(HeardStation.conn == conn)
    )
    places = {
        call: (lat, lon) for call, lat, lon in where_res.tuples() if lat is not None and lon is not None
    }

    stations: list[dict[str, Any]] = []
    never: list[dict[str, Any]] = []
    by_relay: dict[str, Any] | None = None  # whose packet came furthest by way of a digipeater
    relay_best = -1.0
    for call, direct, relayed, missed, first, last, last_missed, far_km, relay_km in res.tuples():
        direct, relayed, missed = int(direct or 0), int(relayed or 0), int(missed or 0)
        if relay_km is not None and relay_best < relay_km <= RELAY_LEGS * range_km:
            relay_best, by_relay = relay_km, {"call": call, "km": round(relay_km, 1)}
        item: dict[str, Any] = {"call": call, "missed": missed}
        place = places.get(call)
        km: float | None = None
        if place is not None:
            item |= {"lat": place[0], "lon": place[1]}
            if me is not None:
                km = haversine_km(me[0], me[1], place[0], place[1])
                item |= {"km": round(km, 1), "bearing": COMPASS[round(bearing(*me, *place) / 45) % 8]}
        if direct + relayed == 0:
            if missed >= NEVER_HEARD_MIN and km is not None and km <= range_km:
                never.append(item | {"last_missed": _iso(last_missed)})
            continue
        heard = direct + relayed
        stations.append(
            item
            | {
                "direct": direct,
                "relayed": relayed,
                "heard": heard,
                "share_pct": round(100 * heard / (heard + missed), 1),
                "first_heard": _iso(first),
                "last_heard": _iso(last),
                "far_km": round(far_km, 1) if far_km is not None else None,
                # Further than this radio can believably hear: most likely a relay that did
                # not mark the path, or a station reporting the wrong position.
                "doubtful": far_km is not None and far_km > range_km,
            }
        )
    stations.sort(key=lambda i: (-i["heard"], i["call"]))
    never.sort(key=lambda i: (i["km"], i["call"]))
    good = [i for i in stations if not i["doubtful"]]
    located = [i for i in good if i["far_km"] is not None]
    furthest = max(located, key=lambda i: i["far_km"], default=None)
    direct_from = max((i for i in located if i["direct"] > 0), key=lambda i: i["far_km"], default=None)

    rings = await _rings(s, conn=conn, since=since, me=me, range_km=range_km)
    until = await tracked_until(s)
    return {
        "conn": conn,
        "months": months,
        "range_km": range_km,
        "located": me is not None,
        "tracked_until": _iso(until),
        "totals": {
            "stations": len(good),
            "heard": sum(i["heard"] for i in good),
            "direct": sum(i["direct"] for i in good),
            "relayed": sum(i["relayed"] for i in good),
            "furthest": {"call": furthest["call"], "km": furthest["far_km"]} if furthest else None,
            # The furthest packet: straight from its sender, and by way of a digipeater.
            "furthest_direct": (
                {"call": direct_from["call"], "km": direct_from["far_km"]} if direct_from else None
            ),
            "furthest_relayed": by_relay,
            "never_heard": len(never),
        },
        "stations": stations[:500],
        "never_heard": never[:15],
        "rings": rings,
    }


async def _rings(
    s: AsyncSession, *, conn: str, since: int | None, me: tuple[float, float] | None, range_km: float
) -> list[dict[str, Any]]:
    """Packets heard and missed by distance from here, from the map squares."""
    if me is None:
        return []
    edges = [0.0, *[float(k) for k in RINGS_KM if k < range_km], float(range_km)]
    rings: list[dict[str, Any]] = [
        {"from_km": a, "to_km": b, "heard": 0, "missed": 0} for a, b in zip(edges, edges[1:], strict=False)
    ]
    when = [HeardCell.conn == conn] + ([HeardCell.month >= since] if since is not None else [])
    res = await s.execute(
        select(HeardCell.lat_i, HeardCell.lon_i, func.sum(HeardCell.heard), func.sum(HeardCell.missed))
        .where(*when)
        .group_by(HeardCell.lat_i, HeardCell.lon_i)
    )
    half = 0.5 / CELLS_PER_DEGREE
    for lat_i, lon_i, heard, missed in res.tuples():
        km = haversine_km(
            me[0], me[1], lat_i / CELLS_PER_DEGREE - 90 + half, lon_i / CELLS_PER_DEGREE - 180 + half
        )
        if km > range_km:
            continue
        ring = rings[min(len(rings) - 1, bisect.bisect_right(edges, km) - 1)]
        ring["heard"] += int(heard or 0)
        ring["missed"] += int(missed or 0)
    for ring in rings:
        total = ring["heard"] + ring["missed"]
        ring["share_pct"] = round(100 * ring["heard"] / total, 1) if total else None
    return rings


async def cells(
    s: AsyncSession,
    *,
    conn: str,
    months: int,
    step: int,
    bounds: tuple[float, float, float, float],
    now: datetime,
    me: tuple[float, float] | None,
    range_km: float,
) -> dict[str, Any]:
    """Squares for the map's Heard from layer inside ``bounds`` (west, south, east, north),
    merged ``step`` to a side.  Each is [row, column, heard, missed, last heard (epoch s)];
    its south-west corner is at row * size - 90, column * size - 180."""
    since = _since(now, months)
    n = CELLS_PER_DEGREE
    west, south, east, north = bounds
    inner = (
        select(
            (HeardCell.lat_i // step).label("row"),
            (HeardCell.lon_i // step).label("col"),
            HeardCell.heard,
            HeardCell.missed,
            HeardCell.last_heard,
        )
        .where(
            HeardCell.conn == conn,
            *([HeardCell.month >= since] if since is not None else []),
            HeardCell.lat_i >= math.floor((south + 90) * n),
            HeardCell.lat_i <= math.floor((north + 90) * n),
            HeardCell.lon_i >= math.floor((west + 180) * n),
            HeardCell.lon_i <= math.floor((east + 180) * n),
        )
        .subquery()
    )
    res = await s.execute(
        select(
            inner.c.row,
            inner.c.col,
            func.sum(inner.c.heard),
            func.sum(inner.c.missed),
            func.max(inner.c.last_heard),
        )
        .group_by(inner.c.row, inner.c.col)
        .limit(MAX_CELLS + 1)
    )
    size = step / n
    out: list[list[int | None]] = []
    set_aside = 0
    for row, col, heard, missed, last in res.tuples():
        heard, missed = int(heard or 0), int(missed or 0)
        if me is not None:
            km = haversine_km(me[0], me[1], (row + 0.5) * size - 90, (col + 0.5) * size - 180)
            if km > range_km + size * 80:  # the whole square is past the limit
                set_aside += heard
                continue
        out.append([int(row), int(col), heard, missed, int(last.timestamp()) if last is not None else None])
    return {
        "conn": conn,
        "months": months,
        "step": step,
        "size_deg": size,
        "cells": out[:MAX_CELLS],
        "truncated": len(out) > MAX_CELLS,
        "max_heard": max((c[2] or 0 for c in out), default=0),
        "set_aside": set_aside,
    }
