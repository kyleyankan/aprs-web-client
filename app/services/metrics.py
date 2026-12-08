"""Figures for Prometheus, served at GET /metrics.

Two kinds.  Counts kept in memory since the app started (packets received and sent on each
connection, estimated airtime): Prometheus turns their growth into rates and copes with them
starting again from zero after a restart.  And figures read from the database when asked for
(stations heard lately, messages, the heard log), kept for half a minute so that a scrape
stays cheap however often it comes.

The text format is small enough to write here without another dependency:
https://prometheus.io/docs/instrumenting/exposition_formats/
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Literal

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import utcnow
from app.models import Message, Packet, Station
from app.services import heard

if TYPE_CHECKING:
    from app.services.station import AprsStation

log = logging.getLogger(__name__)

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
DB_CACHE_S = 30.0
WINDOWS = (("1h", 1), ("24h", 24))
# Every type a packet can be given (app/services/aprs.py).  Each is listed from the start, at
# zero, so that the first packet of a type counts as an increase instead of a new series.
PACKET_TYPES = (
    "position",
    "weather",
    "message",
    "object",
    "item",
    "status",
    "telemetry",
    "telemetry-def",
    "bulletin",
    "query",
    "ack",
    "rej",
    "other",
    "unknown",
)
STATION_KINDS = ("station", "object", "item")


@dataclass(slots=True)
class Family:
    """One metric: its name, what it measures, and a value for each set of labels."""

    name: str
    kind: Literal["counter", "gauge"]
    help: str
    samples: list[tuple[dict[str, str], float]] = field(default_factory=list)

    def add(self, value: float, **labels: str) -> Family:
        self.samples.append((labels, value))
        return self


def _number(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if float(value).is_integer() and abs(value) < 1e15:
        return str(int(value))
    return repr(float(value))


def _label(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def render(families: Iterable[Family]) -> str:
    """The families in Prometheus's text format.  A label with no value is left out, which
    means the same thing."""
    lines: list[str] = []
    for f in families:
        if not f.samples:
            continue
        lines.append(f"# HELP {f.name} " + f.help.replace("\\", "\\\\").replace("\n", "\\n"))
        lines.append(f"# TYPE {f.name} {f.kind}")
        for labels, value in f.samples:
            text = ",".join(f'{k}="{_label(v)}"' for k, v in labels.items() if v != "")
            lines.append(f"{f.name}{{{text}}} {_number(value)}" if text else f"{f.name} {_number(value)}")
    return "\n".join(lines) + "\n"


class Metrics:
    """Counts kept since the app started, and the page Prometheus reads."""

    def __init__(self) -> None:
        self.received: dict[tuple[str, str], int] = {}  # (connection id, packet type)
        self.duplicates: dict[str, int] = {}
        self.invalid: dict[str, int] = {}
        self.sent: dict[tuple[str, str], int] = {}
        self.airtime: dict[tuple[str, str], float] = {}  # (connection id, "rx" or "tx") -> seconds
        self.last_rx: dict[str, float] = {}  # connection id -> Unix time of its newest packet
        self._looked_up: set[str] = set()  # connections whose newest packet was read from the log
        self._db: list[Family] = []
        self._db_at: float | None = None
        self._db_ok = True
        self._lock = asyncio.Lock()

    def packet_received(self, conn: str, ptype: str, *, duplicate: bool, invalid: bool, air_s: float) -> None:
        """One packet arrived on a connection.  ``duplicate``: another connection had already
        delivered it.  ``air_s``: its estimated time on the air (0 unless it came by radio)."""
        self.received[conn, ptype] = self.received.get((conn, ptype), 0) + 1
        if duplicate:
            self.duplicates[conn] = self.duplicates.get(conn, 0) + 1
        if invalid:
            self.invalid[conn] = self.invalid.get(conn, 0) + 1
        if air_s:
            self.airtime[conn, "rx"] = self.airtime.get((conn, "rx"), 0.0) + air_s
        self.last_rx[conn] = time.time()

    def packet_sent(self, conn: str, ptype: str, air_s: float) -> None:
        self.sent[conn, ptype] = self.sent.get((conn, ptype), 0) + 1
        if air_s:
            self.airtime[conn, "tx"] = self.airtime.get((conn, "tx"), 0.0) + air_s

    async def text(self, station: AprsStation, build: str = "") -> str:
        async with self._lock:
            if self._db_at is None or time.monotonic() - self._db_at >= DB_CACHE_S:
                try:
                    self._db = await _from_database(station, self)
                    self._db_ok = True
                except Exception:
                    # Serve what is counted in memory, and the last figures read, and say so.
                    log.exception("Could not read the database for /metrics")
                    self._db_ok = False
                self._db_at = time.monotonic()
        return render([*_live(station, self, build), *self._db])


def _live(station: AprsStation, m: Metrics, build: str) -> list[Family]:
    """What the running app knows without asking the database."""
    out = [
        Family(
            "aprs_build_info",
            "gauge",
            "Always 1. The labels give this station's callsign and the build of its web page.",
        ).add(1, callsign=station.mycall, build=build),
        Family("aprs_start_time_seconds", "gauge", "When the app started, as Unix time.").add(
            station.started_at.timestamp()
        ),
        Family(
            "aprs_database_up", "gauge", "1 if the database answered the last time these figures were read."
        ).add(int(m._db_ok)),
        Family(
            "aprs_transmit_enabled",
            "gauge",
            "1 if the station can transmit: a callsign is set and transmit is not turned off.",
        ).add(int(station.tx_configured and not station.tx_paused)),
        Family("aprs_transmit_paused", "gauge", "1 if transmit was turned off with the TX button.").add(
            int(station.tx_paused)
        ),
        Family("aprs_web_clients", "gauge", "Web pages open on this station right now.").add(
            station.hub.client_count
        ),
    ]
    if station.last_beacon is not None:
        out.append(
            Family(
                "aprs_last_beacon_timestamp_seconds", "gauge", "When the position beacon was last sent."
            ).add(station.last_beacon.timestamp())
        )
    warnings = {(w["kind"], w["conn"]) for w in station.health}
    out.append(
        Family(
            "aprs_unrepeated",
            "gauge",
            "1 while the app warns that nobody is repeating this station's packets.",
        ).add(int(("unheard", "") in warnings))
    )

    info = Family(
        "aprs_connection_info",
        "gauge",
        "Always 1. One per connection: kind is kiss (a radio) or aprsis; band is packet or lora for a radio.",
    )
    enabled = Family("aprs_connection_enabled", "gauge", "1 if the connection is switched on in Settings.")
    up = Family("aprs_connection_up", "gauge", "1 if the connection to the TNC or APRS-IS server is up.")
    connects = Family("aprs_connection_connects_total", "counter", "Times the connection was made.")
    since = Family(
        "aprs_connection_connected_since_timestamp_seconds",
        "gauge",
        "When the connection now up was made. Absent while it is down.",
    )
    frames_in = Family(
        "aprs_connection_frames_received_total", "counter", "Frames or lines read from the connection."
    )
    frames_out = Family(
        "aprs_connection_frames_sent_total", "counter", "Frames or lines written to the connection."
    )
    last = Family(
        "aprs_connection_last_packet_timestamp_seconds",
        "gauge",
        "When the connection last delivered a packet. Absent if it has none in the packet log.",
    )
    quiet = Family(
        "aprs_radio_quiet",
        "gauge",
        "1 while the app warns that this radio has gone quiet: connected, and hearing far less than usual.",
    )
    received = Family(
        "aprs_packets_received_total",
        "counter",
        "Packets received, by connection and type. A packet heard on two connections counts on both.",
    )
    duplicates = Family(
        "aprs_packets_duplicate_total",
        "counter",
        "Packets received that another connection had already delivered.",
    )
    invalid = Family(
        "aprs_packets_invalid_total", "counter", "Packets received that could not be fully decoded."
    )
    sent = Family("aprs_packets_sent_total", "counter", "Packets sent, by connection and type.")
    airtime = Family(
        "aprs_airtime_seconds_total",
        "counter",
        "Estimated time on the air of the packets a radio received (rx) and sent (tx): the Stats page's "
        "estimate, from packet sizes. Its rate is the share of the channel in use.",
    )
    bands = station.radio_bands()
    for st in station.tnc_status():
        cid, kind = st["id"], st["kind"]
        who = {"conn": cid, "name": st["name"]}
        info.add(1, **who, kind=kind, band=bands.get(cid, ""))
        enabled.add(int(st["enabled"]), **who)
        up.add(int(st["connected"]), **who)
        connects.add(st["connects"], **who)
        if st["connected"] and st["connected_since"]:
            since.add(st["connected_since"], **who)
        frames_in.add(st["frames_in"], **who)
        frames_out.add(st["frames_out"], **who)
        if cid in m.last_rx:
            last.add(m.last_rx[cid], **who)
        duplicates.add(m.duplicates.get(cid, 0), **who)
        invalid.add(m.invalid.get(cid, 0), **who)
        seen = {ptype for conn, ptype in [*m.received, *m.sent] if conn == cid}
        for ptype in [*PACKET_TYPES, *sorted(seen - set(PACKET_TYPES))]:
            received.add(m.received.get((cid, ptype), 0), **who, type=ptype)
            sent.add(m.sent.get((cid, ptype), 0), **who, type=ptype)
        if kind == "kiss":
            quiet.add(int(("quiet", cid) in warnings), **who)
            for direction in ("rx", "tx"):
                airtime.add(round(m.airtime.get((cid, direction), 0.0), 3), **who, direction=direction)
    return [
        *out,
        *(info, enabled, up, connects, since, frames_in, frames_out, last, quiet),
        *(received, duplicates, invalid, sent, airtime),
    ]


async def _by_kind(s: AsyncSession, *when: ColumnElement[bool]) -> dict[str, int]:
    """How many stations, objects and items there are, each kind listed even at zero."""
    res = await s.execute(select(Station.kind, func.count()).where(*when).group_by(Station.kind))
    found = {kind: n for kind, n in res.tuples()}
    return {kind: found.get(kind, 0) for kind in [*STATION_KINDS, *sorted(set(found) - set(STATION_KINDS))]}


async def _from_database(station: AprsStation, m: Metrics) -> list[Family]:
    """What only the database knows: who was heard lately, the messages, and the heard log."""
    now = utcnow()
    names = {t.id: t.name for t in station.cfg.tncs}
    heard_by = Family(
        "aprs_connection_stations_heard",
        "gauge",
        "Different senders heard on the connection in the last hour (1h) and day (24h).",
    )
    stations = Family(
        "aprs_stations_heard",
        "gauge",
        "Stations, objects and items heard on any connection in the last hour (1h) and day (24h).",
    )
    known = Family("aprs_stations_known", "gauge", "Stations, objects and items the app remembers, by kind.")
    messages = Family(
        "aprs_messages",
        "gauge",
        "Messages kept, by direction (in, out, or ovh for those overheard between others) and status.",
    )
    unread = Family("aprs_messages_unread", "gauge", "Messages to this station not yet read.")
    heard_packets = Family(
        "aprs_heard_packets_total",
        "counter",
        "Packets a radio received, straight from the sender (direct) or from a digipeater (relayed). "
        "From the heard log, leaving out stations beyond the radio's believable range.",
    )
    by_distance = Family(
        "aprs_heard_distance_packets_total",
        "counter",
        "Packets sent from each distance ring around this station (ring_km), by whether the radio "
        "received them (heard) or only an iGate or a digipeater did (missed). From the heard log.",
    )
    heard_stations = Family(
        "aprs_heard_stations", "gauge", "Transmitters in the radio's heard log, within its believable range."
    )
    never = Family(
        "aprs_never_heard_stations",
        "gauge",
        "Stations in range on the radio's band that it has never received first-hand.",
    )
    furthest = Family(
        "aprs_heard_furthest_meters",
        "gauge",
        "Distance to the furthest transmitter in the radio's heard log, within its believable range.",
    )
    furthest_packet = Family(
        "aprs_heard_furthest_packet_meters",
        "gauge",
        "Distance to the sender of the furthest packet a radio received: straight from the sender "
        "(direct, within the radio's believable range) or by way of a digipeater (relayed).",
    )
    tracked = Family(
        "aprs_heard_log_timestamp_seconds",
        "gauge",
        "How far through the packet log the heard log has counted. It normally trails by a few minutes.",
    )
    async with station.sm() as s:
        # A connection that has delivered nothing since the app started: when did it last?
        for cid in names:
            if cid not in m.last_rx and cid not in m._looked_up:
                m._looked_up.add(cid)
                newest = (
                    await s.execute(
                        select(func.max(Packet.ts)).where(Packet.direction == "rx", Packet.via == cid)
                    )
                ).scalar()
                if newest is not None:
                    m.last_rx.setdefault(cid, newest.timestamp())
        for window, hours in WINDOWS:
            start = now - timedelta(hours=hours)
            res = await s.execute(
                select(Packet.via, func.count(func.distinct(Packet.source)))
                .where(Packet.direction == "rx", Packet.ts >= start)
                .group_by(Packet.via)
            )
            by_conn = {via: n for via, n in res.tuples()}
            for cid, name in names.items():
                heard_by.add(by_conn.get(cid, 0), conn=cid, name=name, window=window)
            lately = await _by_kind(s, Station.last_heard >= start)
            for kind, n in lately.items():
                stations.add(n, kind=kind, window=window)
        for kind, n in (await _by_kind(s)).items():
            known.add(n, kind=kind)
        kept = await s.execute(
            select(Message.direction, Message.status, func.count()).group_by(
                Message.direction, Message.status
            )
        )
        for direction, status, n in kept.tuples():
            messages.add(n, direction=direction, status=status)
        unread.add(
            (
                await s.execute(
                    select(func.count())
                    .select_from(Message)
                    .where(Message.direction == "in", Message.read.is_(False))
                )
            ).scalar_one()
        )

        me = station.location()
        for cid in station.radio_bands():
            t = station.cfg.tnc(cid)
            if t is None:
                continue
            who = {"conn": cid, "name": t.name}
            d = await heard.summary(s, conn=cid, months=0, now=now, me=me, range_km=t.range_km)
            totals = d["totals"]
            heard_packets.add(totals["direct"], **who, how="direct")
            heard_packets.add(totals["relayed"], **who, how="relayed")
            heard_stations.add(totals["stations"], **who)
            never.add(totals["never_heard"], **who)
            if totals["furthest"] is not None:
                furthest.add(totals["furthest"]["km"] * 1000, **who)
            for how in ("direct", "relayed"):
                far = totals[f"furthest_{how}"]
                if far is not None:
                    furthest_packet.add(round(far["km"] * 1000), **who, how=how)
            for ring in d["rings"]:
                # Two digits, so that the rings sort by distance wherever they are listed.
                ring_km = f"{ring['from_km']:02.0f}-{ring['to_km']:02.0f}"
                by_distance.add(ring["heard"], **who, ring_km=ring_km, result="heard")
                by_distance.add(ring["missed"], **who, ring_km=ring_km, result="missed")
        until = await heard.tracked_until(s)
        if until is not None:
            tracked.add(until.timestamp())
    return [
        *(heard_by, stations, known, messages, unread),
        *(heard_packets, by_distance, heard_stations, never, furthest, furthest_packet, tracked),
    ]
