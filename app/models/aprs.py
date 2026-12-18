from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.core.db import UTCDateTime, utcnow


class Base(DeclarativeBase):
    pass


class AppSetting(Base):
    """Small key/value store for runtime state that must survive restarts."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)  # JSON for lists (e.g. TNC connections)


class Packet(Base):
    """Raw log of every frame heard or sent."""

    __tablename__ = "packets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    direction: Mapped[str] = mapped_column(String(2))  # rx / tx
    source: Mapped[str] = mapped_column(String(16), index=True)
    dest: Mapped[str] = mapped_column(String(16))
    path: Mapped[str] = mapped_column(String(128), default="")
    info: Mapped[str] = mapped_column(Text, default="")
    ptype: Mapped[str] = mapped_column(String(16), default="unknown")
    error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tnc: Mapped[str | None] = mapped_column(String(32), nullable=True)  # which TNC heard/sent it
    duplicate: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Connection id(s) it was heard on / sent through, comma separated (see cfg tncs).
    via: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)


class Station(Base):
    """Anything that can be put on the map: stations, objects and items."""

    __tablename__ = "stations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(16), unique=True)
    kind: Mapped[str] = mapped_column(String(8), default="station")  # station/object/item
    source: Mapped[str] = mapped_column(String(16))  # originator (for objects)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    symbol_table: Mapped[str] = mapped_column(String(1), default="/")
    symbol_code: Mapped[str] = mapped_column(String(1), default="/")
    course: Mapped[int | None] = mapped_column(Integer, nullable=True)
    speed_knots: Mapped[float | None] = mapped_column(Float, nullable=True)
    altitude_ft: Mapped[float | None] = mapped_column(Float, nullable=True)
    comment: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[str] = mapped_column(String(255), default="")
    device: Mapped[str | None] = mapped_column(String(64), nullable=True)  # radio/software
    # {connection id: ISO time last heard there}
    heard_on: Mapped[dict[str, str] | None] = mapped_column(JSON, nullable=True)
    weather: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)  # latest report
    telemetry: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)  # latest raw
    area: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)  # shape drawn around it
    path: Mapped[str] = mapped_column(String(128), default="")
    alive: Mapped[bool] = mapped_column(Boolean, default=True)
    local: Mapped[bool] = mapped_column(Boolean, default=False)
    packet_count: Mapped[int] = mapped_column(Integer, default=0)
    first_heard: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_heard: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)


class TrackPoint(Base):
    __tablename__ = "track_points"
    __table_args__ = (Index("ix_track_points_station_ts", "station_id", "ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    station_id: Mapped[int] = mapped_column(ForeignKey("stations.id", ondelete="CASCADE"))
    ts: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (Index("ix_messages_peer_ts", "peer", "ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    direction: Mapped[str] = mapped_column(String(3))  # in / out / ovh (overheard)
    source: Mapped[str] = mapped_column(String(16))
    addressee: Mapped[str] = mapped_column(String(16))
    # The other party, for grouping conversations (for overheard: source).
    peer: Mapped[str] = mapped_column(String(16))
    text: Mapped[str] = mapped_column(String(255))
    msgno: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # out: pending / acked / rejected / failed / sent (no msgno); in: received
    status: Mapped[str] = mapped_column(String(10), default="received")
    tries: Mapped[int] = mapped_column(Integer, default=0)
    next_try: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    # Digipeater path for outgoing messages; None = station default.
    path: Mapped[str | None] = mapped_column(String(80), nullable=True)
    via: Mapped[str | None] = mapped_column(String(128), nullable=True)  # connection ids
    # Which connections to send on (comma separated ids); None = all with Transmit on.
    tx_on: Mapped[str | None] = mapped_column(String(128), nullable=True)


class Bulletin(Base):
    """Bulletins/announcements heard on air, plus our own (``local``)."""

    __tablename__ = "bulletins"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(16), index=True)
    bln_id: Mapped[str] = mapped_column(String(1))
    group: Mapped[str] = mapped_column(String(5), default="")
    text: Mapped[str] = mapped_column(String(255))
    first_heard: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_heard: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    heard_count: Mapped[int] = mapped_column(Integer, default=1)
    local: Mapped[bool] = mapped_column(Boolean, default=False)
    # Transmit schedule (local only)
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    interval_s: Mapped[int] = mapped_column(Integer, default=600)
    tx_remaining: Mapped[int | None] = mapped_column(Integer, nullable=True)  # None = forever
    next_tx: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_tx: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    tx_count: Mapped[int] = mapped_column(Integer, default=0)
    path: Mapped[str | None] = mapped_column(String(80), nullable=True)  # ours; None = default
    via: Mapped[str | None] = mapped_column(String(128), nullable=True)  # connection ids heard on
    tx_on: Mapped[str | None] = mapped_column(String(128), nullable=True)  # ours: send on; None = all


class LocalObject(Base):
    """Objects we own and beacon."""

    __tablename__ = "local_objects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(9), unique=True)
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    symbol_table: Mapped[str] = mapped_column(String(1), default="/")
    symbol_code: Mapped[str] = mapped_column(String(1), default="/")
    comment: Mapped[str] = mapped_column(String(64), default="")
    killed: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    interval_s: Mapped[int] = mapped_column(Integer, default=600)
    tx_remaining: Mapped[int | None] = mapped_column(Integer, nullable=True)
    next_tx: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_tx: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    tx_count: Mapped[int] = mapped_column(Integer, default=0)
    created: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    path: Mapped[str | None] = mapped_column(String(80), nullable=True)  # None = default
    tx_on: Mapped[str | None] = mapped_column(String(128), nullable=True)  # send on; None = all


class WeatherReport(Base):
    __tablename__ = "weather_reports"
    __table_args__ = (Index("ix_weather_station_ts", "station_id", "ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    station_id: Mapped[int] = mapped_column(ForeignKey("stations.id", ondelete="CASCADE"))
    ts: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)


class TelemetryReport(Base):
    __tablename__ = "telemetry_reports"
    __table_args__ = (Index("ix_telemetry_station_ts", "station_id", "ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    station_id: Mapped[int] = mapped_column(ForeignKey("stations.id", ondelete="CASCADE"))
    ts: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    seq: Mapped[str] = mapped_column(String(8), default="")
    analog: Mapped[list[float]] = mapped_column(JSON)
    bits: Mapped[str] = mapped_column(String(8), default="")


class TelemetryDef(Base):
    """PARM/UNIT/EQNS/BITS definitions a station sent for its telemetry."""

    __tablename__ = "telemetry_defs"

    station: Mapped[str] = mapped_column(String(16), primary_key=True)
    parm: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    unit: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    eqns: Mapped[list[float] | None] = mapped_column(JSON, nullable=True)
    bits: Mapped[str | None] = mapped_column(String(8), nullable=True)
    title: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Alert(Base):
    """Something worth the operator's attention: a watched station heard,
    a station coming within range, or an emergency."""

    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(12))  # watch / range / emergency
    station: Mapped[str] = mapped_column(String(16))
    text: Mapped[str] = mapped_column(String(255))
    read: Mapped[bool] = mapped_column(Boolean, default=False)


class HeardStation(Base):
    """One transmitter as one radio knows it, for one calendar month: how often the radio heard
    it, and how often it is known to have transmitted without being heard (app/services/heard.py)."""

    __tablename__ = "heard_stations"
    __table_args__ = (UniqueConstraint("conn", "month", "call", name="uq_heard_stations"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conn: Mapped[str] = mapped_column(String(32))  # connection id of the radio
    month: Mapped[int] = mapped_column(Integer)  # year * 12 + (month - 1), UTC
    call: Mapped[str] = mapped_column(String(16))
    direct: Mapped[int] = mapped_column(Integer, default=0)  # its own packets, heard straight from it
    relayed: Mapped[int] = mapped_column(Integer, default=0)  # other stations' packets heard from it
    missed: Mapped[int] = mapped_column(Integer, default=0)  # it transmitted; this radio did not hear
    first_heard: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_heard: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_missed: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    # Where it was at the latest of those packets, and the furthest it was heard from.
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    far_km: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The furthest it was when one of its own packets reached this radio by way of a digipeater.
    relay_far_km: Mapped[float | None] = mapped_column(Float, nullable=True)


class HeardCell(Base):
    """The same counts by place: one square of the map (0.01 degrees, about 1 km), one radio,
    one calendar month.  ``lat_i`` and ``lon_i`` count squares from 90 S and 180 W."""

    __tablename__ = "heard_cells"
    __table_args__ = (UniqueConstraint("conn", "month", "lat_i", "lon_i", name="uq_heard_cells"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conn: Mapped[str] = mapped_column(String(32))
    month: Mapped[int] = mapped_column(Integer)
    lat_i: Mapped[int] = mapped_column(Integer)
    lon_i: Mapped[int] = mapped_column(Integer)
    heard: Mapped[int] = mapped_column(Integer, default=0)
    missed: Mapped[int] = mapped_column(Integer, default=0)
    last_heard: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_call: Mapped[str | None] = mapped_column(String(16), nullable=True)  # who was heard there last


class PluginData(Base):
    """What a plugin asked the app to remember across restarts (app/plugins/_store.py)."""

    __tablename__ = "plugin_data"
    __table_args__ = (UniqueConstraint("plugin", "key", name="uq_plugin_data"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plugin: Mapped[str] = mapped_column(String(32))  # the plugin's name
    key: Mapped[str] = mapped_column(String(64))
    value: Mapped[str] = mapped_column(Text)  # json.dumps output
    updated: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
