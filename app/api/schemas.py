from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.station_config import normalize_path


class PathMixin(BaseModel):
    """Optional digipeater path; None = station default, "" = direct.
    ``tx_on``: connection ids to send on (comma separated); None = all."""

    path: str | None = Field(default=None, max_length=80)
    tx_on: str | None = Field(default=None, max_length=128, pattern=r"^[a-z0-9_,-]*$")

    @field_validator("path")
    @classmethod
    def _path(cls, v: str | None) -> str | None:
        return None if v is None else normalize_path(v)


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class StationOut(ORM):
    id: int
    name: str
    kind: str
    source: str
    lat: float | None
    lon: float | None
    symbol_table: str
    symbol_code: str
    course: int | None
    speed_knots: float | None
    altitude_ft: float | None
    comment: str
    status: str
    device: str | None = None
    heard_on: dict[str, str] | None = None
    weather: dict[str, Any] | None = None
    telemetry: dict[str, Any] | None = None
    area: dict[str, Any] | None = None
    path: str
    alive: bool
    local: bool
    packet_count: int
    first_heard: datetime
    last_heard: datetime


class AlertOut(ORM):
    id: int
    ts: datetime
    kind: str
    station: str
    text: str
    read: bool


class TrackPointOut(ORM):
    ts: datetime
    lat: float
    lon: float


class PacketOut(ORM):
    id: int
    ts: datetime
    direction: str
    source: str
    dest: str
    path: str
    info: str
    ptype: str
    error: str | None
    tnc: str | None = None
    duplicate: bool = False
    via: str | None = None


class MessageOut(ORM):
    id: int
    ts: datetime
    direction: str
    source: str
    addressee: str
    peer: str
    text: str
    msgno: str | None
    status: str
    tries: int
    read: bool
    path: str | None = None
    via: str | None = None
    tx_on: str | None = None


class BulletinOut(ORM):
    id: int
    source: str
    bln_id: str
    group: str
    text: str
    first_heard: datetime
    last_heard: datetime
    heard_count: int
    local: bool
    active: bool
    interval_s: int
    tx_remaining: int | None
    last_tx: datetime | None
    tx_count: int
    path: str | None = None
    via: str | None = None
    tx_on: str | None = None


class LocalObjectOut(ORM):
    id: int
    name: str
    lat: float
    lon: float
    symbol_table: str
    symbol_code: str
    comment: str
    killed: bool
    active: bool
    interval_s: int
    tx_remaining: int | None
    last_tx: datetime | None
    next_tx: datetime | None
    tx_count: int
    path: str | None = None
    tx_on: str | None = None


CALL_PATTERN = r"^[A-Za-z0-9]{1,6}(-[0-9]{1,2})?$|^[A-Za-z0-9-]{1,9}$"


class MessageIn(PathMixin):
    to: str = Field(pattern=CALL_PATTERN, max_length=9)
    text: str = Field(min_length=1, max_length=500)


class MarkReadIn(BaseModel):
    peer: str = Field(max_length=16)


class BeaconTestIn(BaseModel):
    """Unsaved beacon values from the Settings form, for "Beacon now"."""

    beacon_lat: float = Field(ge=-90, le=90)
    beacon_lon: float = Field(ge=-180, le=180)
    beacon_symbol_table: str = Field(pattern=r"^[/\\A-Z0-9]$")
    beacon_symbol_code: str = Field(pattern=r"^[!-~]$")
    beacon_comment: str = Field(default="", max_length=43)
    beacon_path: str = Field(default="", max_length=80)
    beacon_phg: bool = False
    beacon_power_w: int = Field(default=25, ge=0, le=81)
    beacon_height_ft: int = Field(default=20, ge=10, le=5120)
    beacon_gain_db: int = Field(default=3, ge=0, le=9)
    beacon_dir_deg: int = Field(default=0, ge=0, le=360)
    beacon_tx_on: str = Field(default="", max_length=128, pattern=r"^[a-z0-9_,-]*$")


class TncTestIn(BaseModel):
    host: str = Field(max_length=253)
    port: int = Field(ge=1, le=65535)


class TxSwitchIn(BaseModel):
    enabled: bool


class TileViewIn(BaseModel):
    layer: str = Field(max_length=32)
    west: float = Field(ge=-180, le=180)
    south: float = Field(ge=-90, le=90)
    east: float = Field(ge=-180, le=180)
    north: float = Field(ge=-90, le=90)
    zoom: int = Field(ge=0, le=20)


class TileAreaIn(BaseModel):
    provider: str = Field(max_length=32)
    west: float = Field(ge=-180, le=180)
    south: float = Field(ge=-90, le=90)
    east: float = Field(ge=-180, le=180)
    north: float = Field(ge=-90, le=90)
    zmin: int = Field(default=0, ge=0, le=20)
    zmax: int = Field(ge=0, le=20)


class BulletinIn(PathMixin):
    bln_id: str = Field(pattern=r"^[0-9A-Za-z]$", description="0-9 bulletin, A-Z announcement")
    group: str = Field(default="", pattern=r"^[A-Za-z0-9]{0,5}$")
    text: str = Field(min_length=1, max_length=67)
    interval_s: int = Field(default=600, ge=60, le=86400)
    count: int | None = Field(default=None, ge=1, le=1000, description="None = until stopped")


class ObjectIn(PathMixin):
    name: str = Field(min_length=1, max_length=9, pattern=r"^[ -~]+$")
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    symbol_table: str = Field(default="/", pattern=r"^[/\\A-Z0-9]$")
    symbol_code: str = Field(default="/", pattern=r"^[!-~]$")
    comment: str = Field(default="", max_length=43)
    interval_s: int = Field(default=600, ge=60, le=86400)
    count: int | None = Field(default=None, ge=1, le=1000)


class StatusOut(BaseModel):
    mycall: str
    tx_enabled: bool  # configured AND not paused: transmitting is possible right now
    tx_configured: bool  # MYCALL is a real callsign
    tx_paused: bool  # operator kill switch
    tnc_host: str
    tnc_port: int
    tnc_connected: bool
    tnc_error: str | None
    tncs_up: int = 0
    tncs_enabled: int = 0
    tncs: list[dict[str, Any]] = []
    path: str
    # What needs looking at: a radio gone quiet, transmissions nobody repeats.
    warnings: list[dict[str, str]] = []
    build: str = ""  # fingerprint of the page's files (only from GET /api/status)
    map_default_lat: float
    map_default_lon: float
    map_default_zoom: float
