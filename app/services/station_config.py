"""Station configuration that can be edited at runtime from the Settings page.

Values start from the environment (``.env``) and, once saved in the app,
are stored in the ``app_settings`` table and take precedence.
"""

from __future__ import annotations

import fnmatch
import json
import re
from typing import Any, Literal, Self

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.config import Settings
from app.services import ax25

KEY_PREFIX = "cfg."
_CALL_RE = re.compile(r"^[A-Z0-9]{1,6}(-([0-9]|1[0-5]))?$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]{1,253}$")
NO_CALLS = ("", "N0CALL", "NOCALL")


def normalize_path(v: str) -> str:
    """Validate a digipeater path like ``wide1-1, wide2-1`` -> ``WIDE1-1,WIDE2-1``.
    Empty means direct (no digipeaters)."""
    parts = [p.strip().upper() for p in v.split(",") if p.strip()]
    if len(parts) > 8:
        raise ValueError("at most 8 digipeaters in the path")
    for p in parts:
        try:
            ax25.Address.parse(p)
        except ax25.Ax25Error as exc:
            raise ValueError(f"invalid path element {p!r}") from exc
    return ",".join(parts)


MAX_TNCS = 8
_FILTER_TERM_RE = re.compile(r"^-?[A-Za-z]{1,2}/\S+$")
_ID_RE = re.compile(r"^[a-z0-9_-]{1,16}$")


class TncConfig(BaseModel):
    """One connection: a KISS-over-TCP TNC, or the APRS-IS internet network."""

    id: str = Field(description="Stable identifier, e.g. tnc1")
    kind: Literal["kiss", "aprsis"] = "kiss"
    name: str = Field(default="TNC", min_length=1, max_length=32)
    host: str
    port: int = Field(ge=1, le=65535)
    kiss_port: int = Field(default=0, ge=0, le=15, description="KISS port/channel on the TNC")
    enabled: bool = True
    transmit: bool = Field(default=True, description="Send outgoing packets through this connection")
    # APRS-IS only. Passcode -1 = receive only. Filter uses APRS-IS server
    # syntax (e.g. "r/40.1/-75.3/50"); empty = 50 km around your beacon location.
    passcode: str = Field(default="-1", pattern=r"^-?\d{1,5}$")
    filter: str = Field(default="", max_length=120, pattern=r"^[ -~]*$")
    # Radio only: warn when it hears fewer packets an hour than this.  0 = compare it with
    # what it heard over the last week instead.
    expect_per_hour: int = Field(default=0, ge=0, le=100_000)
    # Radio only, for the heard log.  Which kind of signal it receives: a packet an iGate heard
    # counts as missed only by a radio that could have received it.  "auto" means LoRa when the
    # connection's name says so (see radio_band).
    band: Literal["auto", "packet", "lora"] = "auto"
    # Radio only: a station "heard" from further away than this is set aside as doubtful (usually
    # a relay that did not mark the path), and packets from beyond it are not counted as missed.
    range_km: int = Field(default=150, ge=1, le=20_000)

    @property
    def radio_band(self) -> Literal["packet", "lora"]:
        if self.band == "auto":
            return "lora" if "lora" in self.name.lower() else "packet"
        return self.band

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        v = v.strip().lower()
        if not _ID_RE.match(v):
            raise ValueError("connection id must be 1-16 of a-z, 0-9, - or _")
        return v

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = "".join(c for c in v if c.isprintable()).strip()
        if not v:
            raise ValueError("give the connection a name")
        return v

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip()
        if not _HOST_RE.match(v):
            raise ValueError("enter a hostname or IP address")
        return v

    @field_validator("filter")
    @classmethod
    def _filter(cls, v: str) -> str:
        """Empty, a radius in km (e.g. ``100``), or APRS-IS filter terms
        such as ``r/40.1/-75.3/100 p/K3`` (letters, a slash, then values)."""
        v = " ".join(v.split())
        if not v:
            return v
        if v.isdigit():
            if not 1 <= int(v) <= 2000:
                raise ValueError("APRS-IS range must be 1-2000 km")
            return v
        for term in v.split(" "):
            if not _FILTER_TERM_RE.match(term):
                raise ValueError(
                    f"APRS-IS filter term {term!r} is not valid: use a range in km (e.g. 100) "
                    "or filter syntax such as r/40.1/-75.3/100"
                )
        return v

    @property
    def address(self) -> tuple[str, int, int]:
        return (self.host, self.port, self.kiss_port)


class StationConfig(BaseModel):
    mycall: str = Field(description="Callsign with optional SSID; N0CALL disables transmit")
    aprs_path: str = Field(default="WIDE1-1,WIDE2-1", max_length=80)
    tncs: list[TncConfig] = Field(default_factory=list, max_length=MAX_TNCS)

    beacon_enabled: bool = False
    beacon_lat: float | None = Field(default=None, ge=-90, le=90)
    beacon_lon: float | None = Field(default=None, ge=-180, le=180)
    beacon_symbol_table: str = Field(default="/", pattern=r"^[/\\A-Z0-9]$")
    beacon_symbol_code: str = Field(default="-", pattern=r"^[!-~]$")
    beacon_comment: str = Field(default="", max_length=43)
    beacon_interval_s: int = Field(default=1800, ge=300, le=86400)
    beacon_path: str = Field(default="WIDE1-1,WIDE2-1", max_length=80)
    # PHG (power-height-gain) added to the beacon so others can estimate your range.
    beacon_phg: bool = False
    beacon_power_w: int = Field(default=25, ge=0, le=81)
    beacon_height_ft: int = Field(
        default=20, ge=10, le=5120, description="Antenna height above average terrain"
    )
    beacon_gain_db: int = Field(default=3, ge=0, le=9)
    beacon_dir_deg: int = Field(default=0, ge=0, le=360, description="0 = omni, else compass direction")

    # Separate status text beacon (">text").
    status_enabled: bool = False
    status_text: str = Field(default="", max_length=62)
    status_interval_s: int = Field(default=1800, ge=600, le=86400)

    # Reply to APRS queries (?APRSP, ?APRSS, ?APRST/?PING?, ?APRSD, ?APRS?).
    answer_queries: bool = True

    # Which connections the beacon and status go out on ("" = all with Transmit on).
    beacon_tx_on: str = Field(default="", max_length=128)

    # Map clutter: hide stations/objects whose name or sender matches (one
    # pattern per line, * as wildcard), e.g. "WORK*" or "N1ABC-15".
    hide_patterns: str = Field(default="", max_length=2000)

    # Alerts. Watch list: one callsign pattern per line (* wildcard).
    watch_calls: str = Field(default="", max_length=2000)
    alert_range_km: int = Field(default=0, ge=0, le=500, description="0 = off")
    # Senders to keep quiet, one callsign pattern per line (* wildcard).  Muted: their messages
    # are acknowledged and kept, but raise no notification.  Blocked: their messages, queries
    # and bulletins are ignored, with no acknowledgement and no reply.
    mute_calls: str = Field(default="", max_length=2000)
    block_calls: str = Field(default="", max_length=2000)
    alert_emergency: bool = True

    # Messages: canned replies (one per line), group names we listen to, away auto-reply.
    canned_replies: str = Field(default="QSL, thanks!\nOn my way\nCall me on voice\n73", max_length=1000)
    msg_groups: str = Field(default="CQ,QST,ALL", max_length=120)
    # Group bulletins (BLNnGROUP) to follow; empty = show every group heard.
    bulletin_groups: str = Field(default="", max_length=120)
    away_enabled: bool = False
    away_text: str = Field(default="Away from the radio, will reply later", max_length=60)

    @field_validator("mycall")
    @classmethod
    def _call(cls, v: str) -> str:
        v = v.strip().upper()
        if not _CALL_RE.match(v):
            raise ValueError("callsign must be 1-6 letters/digits with optional -SSID 0-15, e.g. N1ABC-1")
        return v

    @field_validator("aprs_path", "beacon_path")
    @classmethod
    def _path(cls, v: str) -> str:
        return normalize_path(v)

    @field_validator("tncs")
    @classmethod
    def _unique(cls, v: list[TncConfig]) -> list[TncConfig]:
        ids = [t.id for t in v]
        if len(set(ids)) != len(ids):
            raise ValueError("each connection needs its own id")
        addrs = [t.address for t in v]
        if len(set(addrs)) != len(addrs):
            raise ValueError("two connections use the same host, port and KISS channel")
        return v

    @field_validator("msg_groups")
    @classmethod
    def _groups(cls, v: str) -> str:
        groups = [g.strip().upper() for g in v.replace("\n", ",").split(",") if g.strip()]
        for g in groups:
            if not re.match(r"^[A-Z0-9]{1,9}$", g):
                raise ValueError(f"group name {g!r} must be 1-9 letters or digits")
        return ",".join(dict.fromkeys(groups))

    @field_validator("bulletin_groups")
    @classmethod
    def _bulletin_groups(cls, v: str) -> str:
        groups = [g.strip().upper() for g in v.replace("\n", ",").split(",") if g.strip()]
        for g in groups:
            if not re.match(r"^[A-Z0-9]{1,5}$", g):
                raise ValueError(f"bulletin group {g!r} must be 1-5 letters or digits")
        return ",".join(dict.fromkeys(groups))

    @field_validator("hide_patterns", "watch_calls", "mute_calls", "block_calls")
    @classmethod
    def _patterns(cls, v: str) -> str:
        pats = [p.strip().upper() for p in v.replace(",", "\n").splitlines() if p.strip()]
        for p in pats:
            if not re.match(r"^[A-Z0-9*#._ -]{1,16}$", p):
                raise ValueError(f"pattern {p!r}: use letters, digits, - and * (wildcard)")
        return "\n".join(dict.fromkeys(pats))

    @field_validator("canned_replies")
    @classmethod
    def _canned(cls, v: str) -> str:
        lines = [
            "".join(c for c in ln if c.isprintable() and c not in "|~{").strip()[:67] for ln in v.splitlines()
        ]
        return "\n".join(dict.fromkeys(ln for ln in lines if ln))[:1000]

    @field_validator("beacon_comment", "status_text", "away_text")
    @classmethod
    def _comment(cls, v: str) -> str:
        return "".join(c for c in v if c.isprintable() and c not in "|~").strip()

    @model_validator(mode="after")
    def _beacon_needs_position(self) -> Self:
        if self.beacon_enabled and (self.beacon_lat is None or self.beacon_lon is None):
            raise ValueError("set a latitude and longitude before turning the beacon on")
        return self

    @property
    def tx_configured(self) -> bool:
        return self.mycall.split("-")[0] not in NO_CALLS

    def matches(self, patterns: str, *names: str) -> bool:
        """Does any of ``names`` match one of the newline-separated wildcard patterns?"""
        pats = [p for p in patterns.splitlines() if p]
        return any(fnmatch.fnmatchcase(n.upper(), p) for p in pats for n in names if n)

    @property
    def groups(self) -> set[str]:
        return {g for g in self.msg_groups.split(",") if g}

    def tnc(self, tnc_id: str) -> TncConfig | None:
        return next((t for t in self.tncs if t.id == tnc_id), None)

    @classmethod
    def from_settings(cls, settings: Settings) -> StationConfig:
        call = settings.mycall_normalized
        return cls.model_construct(
            mycall=call if _CALL_RE.match(call) else "N0CALL",
            aprs_path=settings.aprs_path,
            tncs=[
                TncConfig.model_construct(
                    id="tnc1",
                    name="TNC",
                    host=settings.tnc_host,
                    port=settings.tnc_port,
                    kiss_port=settings.tnc_kiss_port,
                    enabled=True,
                    transmit=True,
                    kind="kiss",
                    passcode="-1",
                    filter="",
                )
            ],
            **{k: f.default for k, f in cls.model_fields.items() if k not in ("mycall", "aprs_path", "tncs")}
            | {"beacon_path": settings.aprs_path},
        )

    def to_rows(self) -> dict[str, str]:
        rows: dict[str, str] = {}
        for k, v in self.model_dump().items():
            if k == "tncs":
                rows[KEY_PREFIX + k] = json.dumps(v, separators=(",", ":"))
                continue
            rows[KEY_PREFIX + k] = "" if v is None else ("1" if v is True else "0" if v is False else str(v))
        return rows

    def merged(self, rows: dict[str, str]) -> StationConfig:
        """Apply stored values on top of these defaults; bad stored values are ignored."""
        data: dict[str, Any] = self.model_dump()
        try:
            for k, f in type(self).model_fields.items():
                raw = rows.get(KEY_PREFIX + k)
                if raw is None:
                    continue
                ann = f.annotation
                if k == "tncs":
                    data[k] = json.loads(raw)
                elif ann is bool:
                    data[k] = raw == "1"
                elif ann is int:
                    data[k] = int(raw)
                elif ann == float | None:
                    data[k] = float(raw) if raw else None
                else:
                    data[k] = raw
            if KEY_PREFIX + "tncs" not in rows and KEY_PREFIX + "tnc_host" in rows:
                # Saved before multiple connections existed: one TNC in flat keys.
                data["tncs"] = [
                    {
                        "id": "tnc1",
                        "name": "TNC",
                        "host": rows[KEY_PREFIX + "tnc_host"],
                        "port": int(rows.get(KEY_PREFIX + "tnc_port", "8001")),
                        "kiss_port": int(rows.get(KEY_PREFIX + "tnc_kiss_port", "0")),
                    }
                ]
            return type(self).model_validate(data)
        except ValueError:
            return self
