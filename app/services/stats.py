"""Station health and channel statistics for the Stats page.

Everything is counted in the database.  A busy station logs around 100,000 packets a day and
the page asks again every 30 seconds, so loading the packets to count them here is too slow,
and any cap on how many are loaded silently drops part of the window."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    and_,
    case,
    cast,
    exists,
    extract,
    func,
    literal,
    not_,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.db import via_is
from app.models import Packet
from app.services import aprs
from app.services.packet_info import haversine_km, path_hops, used_digis

# Callsigns that software ships with and operators forget to change.
PLACEHOLDER_CALLS = {"NOCALL", "N0CALL", "MYCALL", "NOCALLS", "N0CALLS", "CALL", "CALLSIGN", "TEST"}
_NULL_ISLAND_RE = re.compile(r"0000\.[0 ]{2}[NS].00000\.[0 ]{2}[EW]")
_HAS_WX_RE = re.compile(r"g[\d.]{3}t[-\d.]{3}")
# Raw fields a weather program sends when its sensors are missing: wind and gust
# pinned at 255, or a temperature that overflows its three digits.
_WX_SENTINEL_RE = re.compile(r"s255g255|g255t|t\d{4}(?=[rpPhbLl#]|$)")


def _weather_problem(wx: dict[str, float]) -> str | None:
    """Readings no real sensor produces: a disconnected or misread weather station."""
    bad = []
    if not -100 <= wx.get("temp_f", 60) <= 150:
        bad.append(f"temperature {wx['temp_f']:g}°F")
    for key, label in (("wind_mph", "wind"), ("gust_mph", "gust")):
        if wx.get(key, 0) >= 200:
            bad.append(f"{label} {wx[key]:g} mph")
    if wx.get("humidity", 50) > 100:
        bad.append(f"humidity {wx['humidity']:g}%")
    if "pressure_mb" in wx and not 850 <= wx["pressure_mb"] <= 1090:
        bad.append(f"pressure {wx['pressure_mb']:g} mb")
    return "impossible weather readings: " + ", ".join(bad) if bad else None


def problems_in(source: str, dest: str, path: str, info: str, ptype: str) -> list[str]:
    """The setup mistakes one packet shows: a placeholder callsign, a position of exactly 0,0,
    or weather readings from a sensor that isn't there."""
    problems = []
    if source.split("-")[0].upper() in PLACEHOLDER_CALLS:
        problems.append("placeholder callsign: the operator never set their own")
    if _NULL_ISLAND_RE.search(info):
        problems.append("position is 0°, 0°: no location was set or the GPS has no fix")
    if ptype == "weather" or _HAS_WX_RE.search(info):
        sentinel = _WX_SENTINEL_RE.search(info)
        if sentinel:
            wx_problem: str | None = (
                f"impossible weather readings: the sensor isn't reporting (raw field {sentinel.group(0)})"
            )
        else:
            pkt = aprs.parse(source, dest, [h for h in path.split(",") if h], info)
            wx_problem = _weather_problem(pkt.weather) if pkt.weather else None
        if wx_problem:
            problems.append(wx_problem)
    return problems


def misconfigured(candidates: Iterable[Sequence[Any]]) -> list[dict[str, Any]]:
    """Stations whose packets show a setup mistake.  ``candidates`` are the packets worth a look,
    as (id, source, dest, path, via, info, ptype, ts, packets like it from that station)."""
    found: dict[str, dict[str, Any]] = {}
    newest: dict[str, int] = {}  # id of the packet each station's example comes from
    for pid, source, dest, path, via, info, ptype, ts, count in candidates:
        problems = problems_in(source, dest, path, info, ptype)
        if not problems:
            continue
        e = found.setdefault(source, {"call": source, "problems": [], "packets": 0, "last": ts, "dest": dest})
        e["packets"] = max(e["packets"], int(count))
        # One line per kind of problem; the latest wording wins (readings change).
        kinds = {x.split(":")[0]: x for x in e["problems"]} | {x.split(":")[0]: x for x in problems}
        e["problems"] = list(kinds.values())
        # The newest by id, the order packets were stored in: two can share a time, and a
        # computer's clock can step back.
        if pid > newest.get(source, -1):
            newest[source] = pid
            e |= {"last": ts, "dest": dest, "path": path, "via": via, "example": info.strip()[:120]}
    out = sorted(found.values(), key=lambda e: e["last"], reverse=True)[:50]
    for e in out:
        e["last"] = e["last"].isoformat()
        e["relayed_by"] = used_digis(e.get("path", ""))
        e["digipeated"] = any(h["used"] for h in path_hops(e.get("path", "")))
    return out


BIT_STUFFING = 1.05  # average overhead of HDLC bit stuffing
TAIL_S = 0.03  # trailing flags / TX tail
DEDUPE_S = 30  # the same packet on a second connection within this long is one packet
POSITION_TYPES = ("position", "object", "item")
# A copy is logged within seconds of the first, so its row is among the few hundred before it.
# Looking no further back keeps the search for it quick.
NEARBY_ROWS = 400


def airtime_s(packets: int, hops: int, chars: int, baud: int, txdelay_s: float) -> float:
    """Seconds on the air for ``packets`` AX.25 UI frames that between them have ``hops`` path
    entries and ``chars`` characters of text.  A frame is two addresses and its path entries at
    7 bytes each, control and PID (2), the text, and the checksum (2)."""
    frame_bytes = 18 * packets + 7 * hops + chars
    return packets * (txdelay_s + TAIL_S) + frame_bytes * 8 * BIT_STUFFING / baud


def _epoch(column: Any) -> ColumnElement[int]:
    """Seconds since 1970, as a whole number, on PostgreSQL and SQLite alike."""
    return cast(extract("epoch", column), BigInteger)


def _scope(since: datetime, selected: Sequence[str] | None) -> list[ColumnElement[bool]]:
    """The packets the page is asking about: those in the window, on the selected connections
    (all of them when ``selected`` is None), with a packet heard on several counted once."""
    in_window = Packet.ts >= since
    if selected is None:
        return [in_window, or_(Packet.direction != "rx", Packet.duplicate.is_not(True))]
    conds = [in_window, via_is(Packet.via, selected)]
    if len(selected) > 1:
        # A copy counts unless one of the *selected* connections had already heard the packet.
        first = aliased(Packet)
        heard_already = exists().where(
            first.id < Packet.id,
            first.id >= Packet.id - NEARBY_ROWS,
            first.direction == "rx",
            first.source == Packet.source,
            first.info == Packet.info,
            via_is(first.via, selected),
            _epoch(first.ts) >= _epoch(Packet.ts) - DEDUPE_S,
        )
        conds.append(not_(and_(Packet.direction == "rx", Packet.duplicate.is_(True), heard_already)))
    return conds


async def _series(
    s: AsyncSession,
    scope: list[ColumnElement[bool]],
    radio: ColumnElement[bool],
    now: datetime,
    step_s: int,
) -> list[tuple[int, str, int, int, int, int, int, datetime | None]]:
    """Totals per ``step_s`` of age, direction and radio-or-not:
    (steps ago, direction, radio, packets, path entries, characters, decode errors, newest)."""
    age = literal(int(now.timestamp())) - _epoch(Packet.ts)
    hops = case(
        (Packet.path == "", 0),
        else_=func.length(Packet.path) - func.length(func.replace(Packet.path, ",", "")) + 1,
    )
    rows = (
        select(
            (age // step_s).label("step"),
            Packet.direction.label("direction"),
            case((radio, 1), else_=0).label("radio"),
            hops.label("hops"),
            func.length(Packet.info).label("chars"),
            case((Packet.error.is_not(None), 1), else_=0).label("bad"),
            Packet.ts.label("ts"),
        )
        .where(*scope)
        .subquery()
    )
    q = select(
        rows.c.step,
        rows.c.direction,
        rows.c.radio,
        func.count(),
        func.coalesce(func.sum(rows.c.hops), 0),
        func.coalesce(func.sum(rows.c.chars), 0),
        func.coalesce(func.sum(rows.c.bad), 0),
        func.max(rows.c.ts),
    ).group_by(rows.c.step, rows.c.direction, rows.c.radio)
    return [
        (int(step), direction, int(is_radio), int(n), int(hop_count), int(chars), int(bad), newest)
        for step, direction, is_radio, n, hop_count, chars, bad, newest in (await s.execute(q)).tuples()
    ]


async def _latest_per_station(
    s: AsyncSession, scope: list[ColumnElement[bool]], cond: ColumnElement[bool]
) -> list[Sequence[Any]]:
    """For each station with packets matching ``cond``: its newest such packet and how many."""
    per = (
        select(Packet.source.label("source"), func.count().label("n"), func.max(Packet.id).label("last"))
        .where(*scope, Packet.direction == "rx", cond)
        .group_by(Packet.source)
        .subquery()
    )
    newest = aliased(Packet)
    q = select(
        newest.id,
        newest.source,
        newest.dest,
        newest.path,
        newest.via,
        newest.info,
        newest.ptype,
        newest.ts,
        per.c.n,
    ).join(per, newest.id == per.c.last)
    return list((await s.execute(q)).tuples())


async def _misconfigured(s: AsyncSession, scope: list[ColumnElement[bool]]) -> list[dict[str, Any]]:
    """The database picks out the few packets that could show a mistake; ``problems_in`` decides."""
    call = func.upper(Packet.source)
    placeholder = or_(*[or_(call == c, call.like(f"{c}-%")) for c in sorted(PLACEHOLDER_CALLS)])
    zero_zero = or_(*[Packet.info.like(f"%0000.__{ns}_00000.__{ew}%") for ns in "NS" for ew in "EW"])
    weather = or_(Packet.ptype == "weather", Packet.info.like("%g___t___%"))
    return misconfigured(
        [
            *await _latest_per_station(s, scope, or_(placeholder, zero_zero)),
            # The newest weather report of each station: what its sensors say now.
            *await _latest_per_station(s, scope, weather),
        ]
    )


async def compute(
    s: AsyncSession,
    now: datetime,
    hours: float,
    *,
    selected: Collection[str] | None,
    connections: Sequence[tuple[str, str]],
    baud: int,
    txdelay_ms: int,
    me: tuple[float | None, float | None],
) -> dict[str, Any]:
    """Statistics for the last ``hours``.  ``connections`` are (id, kind) of the configured
    connections and ``selected`` the ids to count (None for all).  Airtime and everything read
    from the path a packet took are worked out from radio ("kiss") connections only: a packet
    from the internet took no time on the channel this station listens to."""
    txdelay_s = txdelay_ms / 1000
    window_s = hours * 3600
    since = now - timedelta(hours=hours)
    known = [c for c, _ in connections]
    chosen = sorted(set(selected)) if selected else None
    if chosen is not None and set(chosen) >= set(known):
        chosen = None
    radio_ids = [c for c, kind in connections if kind == "kiss" and (chosen is None or c in chosen)]
    radio = via_is(Packet.via, radio_ids)
    scope = _scope(since, chosen)
    heard = [*scope, Packet.direction == "rx"]

    # Time series: hourly over the window, per minute over the last hour.
    n_hours = max(1, int(round(hours)))
    blank = {"rx": 0, "tx": 0, "rx_radio": 0, "air_s": 0.0}
    hourly: list[dict[str, float]] = [dict(blank) for _ in range(n_hours)]
    minutes: list[dict[str, float]] = [dict(blank) for _ in range(60)]
    count = {"rx": 0, "tx": 0}
    on_radio = {"rx": 0, "tx": 0}
    air = {"rx": 0.0, "tx": 0.0}
    newest: dict[str, datetime] = {}
    errors = rx_last_10m = 0
    ten_minutes: dict[int, float] = {}
    for step, direction, is_radio, n, hop_count, chars, bad, last in await _series(s, scope, radio, now, 600):
        if direction not in count:
            continue
        count[direction] += n
        if last is not None and (direction not in newest or last > newest[direction]):
            newest[direction] = last
        if direction == "rx":
            errors += bad
            rx_last_10m += n if step == 0 else 0
        seconds = airtime_s(n, hop_count, chars, baud, txdelay_s) if is_radio else 0.0
        if is_radio:
            on_radio[direction] += n
            air[direction] += seconds
            ten_minutes[step] = ten_minutes.get(step, 0.0) + seconds
        h = n_hours - 1 - step // 6
        if 0 <= h < n_hours:
            hourly[h][direction] += n
            hourly[h]["air_s"] += seconds
            if is_radio and direction == "rx":
                hourly[h]["rx_radio"] += n
    last_hour = [Packet.ts >= now - timedelta(hours=1), *scope[1:]]
    for step, direction, is_radio, n, hop_count, chars, _bad, _last in await _series(
        s, last_hour, radio, now, 60
    ):
        m = 59 - step
        if direction in count and 0 <= m < 60:
            minutes[m][direction] += n
            if is_radio:
                minutes[m]["air_s"] += airtime_s(n, hop_count, chars, baud, txdelay_s)
                minutes[m]["rx_radio"] += n if direction == "rx" else 0
    for b in hourly:
        b["util_pct"] = round(100 * b["air_s"] / 3600, 2)
        b["air_s"] = round(b["air_s"], 1)
    for b in minutes:
        b["util_pct"] = round(100 * b["air_s"] / 60, 1)
        b["air_s"] = round(b["air_s"], 2)
    peak = max(ten_minutes.values(), default=0.0)

    # Who and what.
    by_source = (
        await s.execute(
            select(Packet.source, func.count())
            .where(*heard)
            .group_by(Packet.source)
            .order_by(func.count().desc())
        )
    ).tuples()
    sources = [(call, int(n)) for call, n in by_source]
    by_type = (
        await s.execute(select(Packet.ptype, func.count()).where(*heard).group_by(Packet.ptype))
    ).tuples()
    types = sorted(((t, int(n)) for t, n in by_type), key=lambda x: -x[1])
    by_connection = (
        await s.execute(
            select(Packet.via, func.count())
            .where(Packet.ts >= since, Packet.direction == "rx")
            .group_by(Packet.via)
        )
    ).tuples()
    per_connection = {(c or "?"): int(n) for c, n in by_connection}
    counted_on = per_connection if chosen is None else {c: per_connection.get(c, 0) for c in chosen}

    # How: the digipeaters named in the paths, of every packet counted ...
    digis: Counter[str] = Counter()
    by_path = (
        await s.execute(select(Packet.path, func.count()).where(*heard).group_by(Packet.path))
    ).tuples()
    for path, n in by_path:
        for call in used_digis(path):
            digis[call] += int(n)
    # ... and, from the radio's packets alone, who this station hears with its own antenna.
    direct = digipeated = 0
    last_hop_heard: Counter[str] = Counter()
    ranges: dict[str, dict[str, Any]] = {}
    if radio_ids:
        by_route = (
            await s.execute(
                select(Packet.source, Packet.path, func.count())
                .where(*heard, radio)
                .group_by(Packet.source, Packet.path)
            )
        ).tuples()
        for source, path, n in by_route:
            used = [h for h in path_hops(path) if h["used"]]
            named = used_digis(path)
            if used:
                digipeated += int(n)
                if named and not used[-1]["alias"]:
                    last_hop_heard[named[-1]] += int(n)
            else:
                direct += int(n)
                last_hop_heard[source] += int(n)
        mylat, mylon = me
        if mylat is not None and mylon is not None:
            positions = (
                await s.execute(
                    select(Packet.source, Packet.dest, Packet.info)
                    .where(*heard, radio, Packet.ptype.in_(POSITION_TYPES), Packet.path.not_like("%*%"))
                    .distinct()
                    .limit(20_000)
                )
            ).tuples()
            for source, dest, info in positions:
                pos = aprs.parse(source, dest, [], info).position
                if pos is not None:
                    km = haversine_km(mylat, mylon, pos.lat, pos.lon)
                    if km > ranges.get(source, {}).get("km", -1):
                        ranges[source] = {"call": source, "km": round(km, 1)}

    air_all = air["rx"] + air["tx"]
    return {
        "window_hours": hours,
        "assumptions": {"baud": baud, "txdelay_ms": txdelay_ms},
        "packets": {
            "rx": count["rx"],
            "tx": count["tx"],
            "rx_radio": on_radio["rx"],
            "tx_radio": on_radio["tx"],
            "decode_errors": errors,
        },
        "rates": {
            "rx_per_hour": round(count["rx"] / hours, 1),
            "tx_per_hour": round(count["tx"] / hours, 1),
            "rx_last_10m": rx_last_10m,
        },
        "airtime": {
            "radio_connections": radio_ids,
            "rx_s": round(air["rx"], 1),
            "tx_s": round(air["tx"], 1),
            "util_pct": round(100 * air_all / window_s, 2),
            "tx_util_pct": round(100 * air["tx"] / window_s, 3),
            "tx_share_pct": round(100 * air["tx"] / air_all, 1) if air_all else 0.0,
            "peak_10m_pct": round(100 * peak / 600, 1),
        },
        "stations_heard": len(sources),
        "direct_pct": round(100 * direct / on_radio["rx"], 1) if on_radio["rx"] else None,
        "digipeated_pct": round(100 * digipeated / on_radio["rx"], 1) if on_radio["rx"] else None,
        "top_stations": [{"call": c, "packets": n} for c, n in sources[:10]],
        "top_digis": [{"call": c, "packets": n} for c, n in digis.most_common(10)],
        "heard_on_rf": [{"call": c, "packets": n} for c, n in last_hop_heard.most_common(10)],
        "types": dict(types),
        "longest_direct": sorted(ranges.values(), key=lambda r: -r["km"])[:5],
        "misconfigured": await _misconfigured(s, scope),
        "last_rx": newest["rx"].isoformat() if "rx" in newest else None,
        "last_tx": newest["tx"].isoformat() if "tx" in newest else None,
        "hourly": hourly,
        "minutes": minutes,
        "per_connection": per_connection,
        "duplicates_dropped": max(0, sum(counted_on.values()) - count["rx"]),
    }
