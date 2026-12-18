"""What the plugin API hands back: small records that cannot be changed.

Read them by attribute, never by position: a later version may add fields at the end.  Only the
standard library is imported here, so nothing in this module depends on the rest of the app.
(A module whose name starts with ``_`` is not looked at for plugins.)
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class Connection:
    """One configured connection, as the operator set it up and as it is right now."""

    id: str
    name: str
    radio: bool  # True for a TNC, False for APRS-IS
    enabled: bool
    connected: bool
    connected_since: datetime | None  # aware UTC; None while not connected
    warning: str | None  # the app's own quiet-radio warning for this connection, if any


@dataclass(frozen=True, slots=True)
class HeardSummary:
    """What one connection received from other stations in a stretch of time."""

    packets: int
    stations: frozenset[str]  # the senders, in upper case
    direct: frozenset[str]  # heard straight from the station itself, no digipeater


@dataclass(frozen=True, slots=True)
class HeardEntry:
    """One transmitter in the heard log, summed over the radios that are switched on."""

    call: str
    direct: int  # its own packets, heard straight from it
    relayed: int  # other stations' packets that it repeated to this station
    last_heard: datetime | None  # aware UTC


@dataclass(frozen=True, slots=True)
class LoggedPacket:
    """One received packet from the packet log, with the same fields as a packet event."""

    id: int
    ts: datetime  # aware UTC
    source: str
    dest: str
    path: str  # the stored text, "" when there is none
    info: str
    via: str  # the one connection that received it
    duplicate: bool  # a second copy of a packet another connection had already delivered


@dataclass(frozen=True, slots=True)
class ConnectionCount:
    """What one connection received in a stretch of time."""

    packets: int
    stations: int  # different senders


@dataclass(frozen=True, slots=True)
class PacketCounts:
    """Packets received and sent in a stretch of time."""

    packets: int  # received from other stations, each connection's copy counted
    stations: int  # different senders
    sent: int  # transmitted by this station
    by_connection: dict[str, ConnectionCount]  # by connection id, in the operator's order


@dataclass(frozen=True, slots=True)
class LogRange:
    """The times of the first and last received packet still in the log (aware UTC).  Both are
    None when there is none."""

    oldest: datetime | None
    newest: datetime | None


@dataclass(frozen=True, slots=True)
class MessageCounts:
    """Messages to and from this station in a stretch of time."""

    received: int
    sent: int
    unacknowledged: int  # sent in that time and never acknowledged
    unread: int  # incoming and unread right now, whatever the stretch of time


@dataclass(frozen=True, slots=True)
class Position:
    """Where a packet says a station or object is."""

    lat: float
    lon: float
    symbol_table: str
    symbol_code: str
    course: int | None  # degrees
    speed_knots: float | None
    altitude_ft: float | None


@dataclass(frozen=True, slots=True)
class ParsedPacket:
    """What a packet says, as far as the app can read it.  ``error`` is set when it cannot."""

    source: str  # for a third-party packet: the station the packet inside is from
    dest: str
    type: str  # "position", "object", "item", "message", "weather", "status", "other", "unknown", ...
    error: str | None
    third_party: bool  # carried here inside another station's packet
    position: Position | None
    comment: str
    name: str | None  # of an object or item
    addressee: str | None
    text: str | None
    msgno: str | None
    status: str | None
    weather: Mapping[str, float] | None  # only the readings the packet has
    telemetry: Mapping[str, Any] | None


@dataclass(frozen=True, slots=True)
class PathInfo:
    """What a packet's path says about how one copy of it arrived."""

    by_radio: bool  # this copy shows a radio hop; False: it came purely over the internet
    relayed: bool  # a digipeater passed it on
    heard_from: str | None  # whose transmission the receiver picked up; None when no station is named
    direct: bool  # heard straight from the sender
    digipeaters: tuple[str, ...]  # the used hops that are not WIDEn/TRACEn aliases, as written, in order
    igate: str | None  # for a copy from APRS-IS: the iGate that heard it on the air
