"""What the built-in plugins share: reading the packet log one radio at a time, and saying
times and distances.  (A module whose name starts with ``_`` is not looked at for plugins.)"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from app.models import Packet, Station
from app.services import heard
from app.services.packet_info import haversine_km

if TYPE_CHECKING:
    from app.services.station import AprsStation

KM_PER_MILE = 1.609344


@dataclass
class Heard:
    """What one radio heard in a stretch of time."""

    packets: int = 0
    stations: set[str] = field(default_factory=set)
    direct: set[str] = field(default_factory=set)  # heard straight from the station itself


def radios(station: AprsStation) -> dict[str, str]:
    """The radio connections that are switched on: id -> name.  APRS-IS is not a radio."""
    return {t.id: t.name for t in station.cfg.tncs if t.kind == "kiss" and t.enabled}


async def heard_between(station: AprsStation, conn: str, start: datetime, end: datetime) -> Heard:
    out = Heard()
    q = select(Packet.source, Packet.path).where(
        Packet.direction == "rx",
        Packet.via == conn,
        Packet.ts >= start,
        Packet.ts < end,
        Packet.source != station.mycall,
    )
    async with station.sm() as s:
        for source, path in (await s.execute(q)).all():
            call = source.upper()
            out.packets += 1
            out.stations.add(call)
            route = heard.route(source, path)
            if route.radio and route.last == call:
                out.direct.add(call)
    return out


async def farthest(station: AprsStation, calls: set[str]) -> tuple[str, float] | None:
    """The one of these stations that is farthest from this station's own position, with the
    distance in km.  None when this station has no position set, or none of them has one."""
    cfg = station.cfg
    if cfg.beacon_lat is None or cfg.beacon_lon is None or not calls:
        return None
    q = select(Station.name, Station.lat, Station.lon).where(Station.name.in_(sorted(calls)))
    best: tuple[str, float] | None = None
    async with station.sm() as s:
        for name, lat, lon in (await s.execute(q)).all():
            if lat is None or lon is None:
                continue
            km = haversine_km(cfg.beacon_lat, cfg.beacon_lon, lat, lon)
            if best is None or km > best[1]:
                best = (name, km)
    return best


def distance(km: float, units: str = "mi") -> str:
    return f"{km:.0f} km" if units == "km" else f"{km / KM_PER_MILE:.0f} mi"


def span(gap: timedelta) -> str:
    minutes = int(gap.total_seconds() // 60)
    if minutes >= 48 * 60:
        return f"{minutes // 1440} days"
    if minutes >= 90:
        hours, rest = divmod(minutes, 60)
        return f"{hours} h" if rest < 5 or hours >= 10 else f"{hours} h {rest} min"
    return f"{max(minutes, 0)} min"
