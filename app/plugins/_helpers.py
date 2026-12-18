"""Helpers for plugins: reading a packet and its path, and saying distances and times.

Everything here is plain computation: no database, no network, nothing awaited, so it is safe
on every packet and inside ``asyncio.to_thread``.  This is the one place that reaches into the
app's own services on behalf of plugins, which import these names from ``app.plugins``.
(A module whose name starts with ``_`` is not looked at for plugins.)
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Final

from app.plugins._types import ParsedPacket, PathInfo, Position
from app.services import aprs, heard, packet_info
from app.services.aprs import AprsError
from app.services.station import TxDisabled

__all__ = [
    "KM_PER_MILE",
    "MAX_MESSAGE_TEXT",
    "AprsError",
    "TxDisabled",
    "distance_km",
    "format_distance",
    "format_span",
    "parse_packet",
    "parse_time",
    "read_path",
    "split_message",
]

MAX_MESSAGE_TEXT: Final[int] = aprs.MAX_MESSAGE_TEXT  # 67: the most text one APRS message holds
KM_PER_MILE: Final[float] = 1.609344

# In a path from APRS-IS: what follows this says how the packet reached the internet.
_Q_RE = re.compile(r"^q[A-Za-z]{2}$")


def parse_packet(source: str, dest: str, path: str, info: str) -> ParsedPacket:
    """Read a packet from the four fields a packet event carries (``path`` as the stored text,
    "W3DIGI-1*,WIDE2-1").  Never raises: a packet that cannot be read has ``error`` set."""
    try:
        pkt = aprs.parse(source, dest, [h.rstrip("*") for h in path.split(",") if h], info)
    except Exception as exc:  # the parser means to catch its own errors; this keeps the promise
        return ParsedPacket(
            source=source,
            dest=dest,
            type="unknown",
            error=str(exc) or exc.__class__.__name__,
            third_party=False,
            position=None,
            comment="",
            name=None,
            addressee=None,
            text=None,
            msgno=None,
            status=None,
            weather=None,
            telemetry=None,
        )
    at = pkt.position
    position = (
        None
        if at is None
        else Position(
            at.lat, at.lon, at.symbol_table, at.symbol_code, at.course, at.speed_knots, at.altitude_ft
        )
    )
    return ParsedPacket(
        source=pkt.source,
        dest=pkt.dest,
        type=pkt.type,
        error=pkt.error,
        third_party=pkt.third_party,
        position=position,
        comment=pkt.comment,
        name=pkt.name,
        addressee=pkt.addressee,
        text=pkt.text,
        msgno=pkt.msgno,
        status=pkt.status,
        weather=None if pkt.weather is None else MappingProxyType(pkt.weather),
        telemetry=None if pkt.telemetry is None else MappingProxyType(pkt.telemetry),
    )


def read_path(source: str, path: str) -> PathInfo:
    """Read a stored path: whether this copy came by radio, who relayed it, and whose
    transmission the receiver picked up.

    For a copy from APRS-IS that an iGate took off the air, ``by_radio`` is True and the
    receiver is that iGate, not your radio: check the connection (``ctx.radios()``) as well."""
    route = heard.route(source, path)
    hops = path.split(",")
    q_at = next((i for i, hop in enumerate(hops) if _Q_RE.match(hop)), -1)
    rf = path if q_at < 0 else ",".join(hops[:q_at])
    return PathInfo(
        by_radio=route.radio,
        relayed=route.relayed,
        heard_from=route.last if route.radio else None,
        direct=route.radio and not route.relayed and route.last == source.upper(),
        # Without a * nothing in the path was used, so nobody relayed it.
        digipeaters=tuple(packet_info.used_digis(rf)) if "*" in rf else (),
        igate=route.igate,
    )


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """The distance between two places in km, along the surface of the earth."""
    return packet_info.haversine_km(lat1, lon1, lat2, lon2)


def format_distance(km: float, units: str = "mi") -> str:
    """ "12 mi", or "19 km" with ``units="km"``."""
    return f"{km:.0f} km" if units == "km" else f"{km / KM_PER_MILE:.0f} mi"


def format_span(gap: timedelta) -> str:
    """ "35 min", "3 h 20 min", "4 days"."""
    minutes = int(gap.total_seconds() // 60)
    if minutes >= 48 * 60:
        return f"{minutes // 1440} days"
    if minutes >= 90:
        hours, rest = divmod(minutes, 60)
        return f"{hours} h" if rest < 5 or hours >= 10 else f"{hours} h {rest} min"
    return f"{max(minutes, 0)} min"


def split_message(text: str) -> list[str]:
    """The pieces a long text would be sent as, each at most MAX_MESSAGE_TEXT characters and
    cut between words; ``len()`` of the result is how many messages it takes."""
    return aprs.split_text(text)


def parse_time(value: object) -> datetime | None:
    """A time from the ISO text that events carry and that a plugin puts in its store, or None
    when it is not a time.  Text without a time zone is taken as UTC."""
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)
