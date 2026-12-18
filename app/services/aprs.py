"""APRS information-field parsing and encoding (APRS 1.0.1 + common extensions).

Covers what a client needs: positions (uncompressed, compressed, Mic-E),
objects, items, messages/acks/rejs (incl. reply-acks), bulletins and
announcements, status and third-party packets. Standard library only.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.services.ax25 import Ax25Frame

MAX_MESSAGE_TEXT = 67
MAX_OBJECT_COMMENT = 43


@dataclass
class Position:
    lat: float
    lon: float
    symbol_table: str
    symbol_code: str
    course: int | None = None  # degrees
    speed_knots: float | None = None
    altitude_ft: float | None = None
    phg: dict[str, float] | None = None  # power_w, height_ft, gain_db, dir_deg, range_mi


@dataclass
class AprsPacket:
    source: str
    dest: str
    path: list[str]
    info: str
    type: str = "unknown"
    # position / object / item
    position: Position | None = None
    comment: str = ""
    name: str | None = None  # object/item name
    alive: bool = True
    messaging: bool = False
    # message / ack / rej / bulletin
    addressee: str | None = None
    text: str | None = None
    msgno: str | None = None
    reply_ack: str | None = None
    bulletin_id: str | None = None
    bulletin_group: str | None = None
    # status
    status: str | None = None
    third_party: bool = False
    error: str | None = None
    extra: dict[str, str] = field(default_factory=dict)
    # Weather report: temp_f, humidity, pressure_mb, wind_dir, wind_mph, gust_mph,
    # rain_1h_in, rain_24h_in, rain_midnight_in, luminosity (only keys present).
    weather: dict[str, float] | None = None
    # Telemetry: {"seq": str, "analog": [5 floats], "bits": "01010101"} or a
    # definition {"def": "PARM"|"UNIT"|"EQNS"|"BITS", "values": [...]}.
    telemetry: dict[str, Any] | None = None
    # Shape drawn around an object: {"kind": "polygon"|"line", "points": [[lat, lon], ...],
    # "color": "#rrggbb", "style": "solid"|"dashed"|"double", "filled": bool,
    # "shape": "circle"|"box"|..., "format": "area"|"multiline"} (see parse_area). Storms
    # use {"format": "storm", "kind": "rings", "rings": [...], "storm": {...}} (parse_storm).
    area: dict[str, Any] | None = None


class AprsError(ValueError):
    pass


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

_UNCOMP_RE = re.compile(r"^(\d{2})(\d{2}\.\d{2})([NS])(.)(\d{3})(\d{2}\.\d{2})([EW])(.)")
_CSE_SPD_RE = re.compile(r"^(\d{3})/(\d{3})")
_ALT_RE = re.compile(r"/A=(-?\d{5,6})")
_THIRD_PARTY_RE = re.compile(r"^([^>]+)>([^,:]+)((?:,[^,:]+)*):(.*)$", re.DOTALL)
_ACKREJ_RE = re.compile(r"^(ack|rej)([A-Za-z0-9]{1,5})\}?\s*$")


def decode_info(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def parse_frame(frame: Ax25Frame) -> AprsPacket:
    return parse(str(frame.source), str(frame.dest), frame.path(), decode_info(frame.info))


def parse(source: str, dest: str, path: list[str], info: str) -> AprsPacket:
    pkt = AprsPacket(source=source, dest=dest, path=path, info=info)
    info = info.rstrip("\r\n")
    if not info:
        pkt.error = "empty information field"
        return pkt
    try:
        _parse_into(pkt, info)
    # Never raises, whatever was received.  OverflowError: a character far outside the range a
    # field allows, read as a number (a compressed speed, a PHG height).  RecursionError: one
    # third-party packet wrapped in another, hundreds deep.
    except (AprsError, ValueError, IndexError, OverflowError, RecursionError) as exc:
        pkt.type = "unknown"
        pkt.position = None
        pkt.error = str(exc) or exc.__class__.__name__
    return pkt


def _parse_into(pkt: AprsPacket, info: str) -> None:
    dti = info[0]
    if dti in "!=":
        pkt.type = "position"
        pkt.messaging = dti == "="
        _parse_position_body(pkt, info[1:])
    elif dti in "/@":
        pkt.type = "position"
        pkt.messaging = dti == "@"
        _parse_position_body(pkt, info[8:])  # skip 7-char timestamp
    elif dti == ";":
        _parse_object(pkt, info)
    elif dti == ")":
        _parse_item(pkt, info)
    elif dti == ":":
        _parse_message(pkt, info)
    elif dti == ">":
        pkt.type = "status"
        pkt.status = info[1:].strip()
    elif dti in "`'\x1c\x1d":
        _parse_mic_e(pkt, info)
    elif dti == "}":
        _parse_third_party(pkt, info)
    elif dti == "_":
        # Positionless weather: _MMDDHHMM then cDDDsSSS...
        pkt.type = "weather"
        pkt.weather, pkt.comment = parse_weather(info[9:], positionless=True)
    elif dti == "T" and info.startswith("T#"):
        _parse_telemetry(pkt, info)
    elif dti == "?":
        # General query, e.g. ?APRS? or ?WX?
        pkt.type = "query"
        pkt.text = info[1:].split("?")[0].strip().upper()
    else:
        # Some stations put '!' position later in the packet (up to char 40).
        idx = info.find("!", 0, 40)
        if idx > 0 and len(info) > idx + 13:
            try:
                pkt.type = "position"
                _parse_position_body(pkt, info[idx + 1 :])
                return
            except (AprsError, ValueError, OverflowError):
                pkt.type = "unknown"
                pkt.position = None
        pkt.type = "other"


def _parse_third_party(pkt: AprsPacket, info: str) -> None:
    m = _THIRD_PARTY_RE.match(info[1:])
    if not m:
        raise AprsError("malformed third-party header")
    inner_path = [p for p in m.group(3).split(",") if p]
    inner = parse(m.group(1), m.group(2), inner_path, m.group(4))
    for name in pkt.__dataclass_fields__:
        if name not in ("info",):
            setattr(pkt, name, getattr(inner, name))
    pkt.third_party = True
    if inner.error:
        raise AprsError(inner.error)


def _parse_position_body(pkt: AprsPacket, body: str) -> None:
    """Parse ``lat/table/lon/code[ext][comment]`` (either encoding)."""
    if not body:
        raise AprsError("missing position")
    if body[0].isdigit() or body[0] == " ":
        pos, rest = _parse_uncompressed(body)
    else:
        pos, rest = _parse_compressed(body)
    pkt.position = pos
    pkt.comment = _extract_extensions(pkt, pos, rest)


def _parse_uncompressed(body: str) -> tuple[Position, str]:
    if len(body) < 19:
        raise AprsError("position too short")
    # Position ambiguity replaces trailing digits with spaces.
    chunk = body[:8].replace(" ", "0") + body[8] + body[9:18].replace(" ", "0") + body[18]
    m = _UNCOMP_RE.match(chunk)
    if not m:
        raise AprsError("invalid uncompressed position")
    lat = int(m.group(1)) + float(m.group(2)) / 60
    if m.group(3) == "S":
        lat = -lat
    lon = int(m.group(5)) + float(m.group(6)) / 60
    if m.group(7) == "W":
        lon = -lon
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise AprsError("position out of range")
    return Position(lat, lon, m.group(4), m.group(8)), body[19:]


def _b91(s: str) -> int:
    v = 0
    for c in s:
        o = ord(c) - 33
        if not 0 <= o <= 90:
            raise AprsError("invalid base91 character")
        v = v * 91 + o
    return v


def _parse_compressed(body: str) -> tuple[Position, str]:
    if len(body) < 13:
        raise AprsError("compressed position too short")
    table = body[0]
    if "a" <= table <= "j":
        table = chr(ord(table) - ord("a") + ord("0"))
    if not (table in "/\\" or table.isdigit() or "A" <= table <= "Z"):
        raise AprsError("invalid symbol table")
    lat = 90 - _b91(body[1:5]) / 380926
    lon = -180 + _b91(body[5:9]) / 190463
    pos = Position(lat, lon, table, body[9])
    c, s, t = body[10], body[11], body[12]
    if c != " ":
        ctype = ord(t) - 33
        if (ctype >> 3) & 0x03 == 2:  # GGA source: cs is altitude
            pos.altitude_ft = 1.002 ** _b91(c + s)
        elif "!" <= c <= "z":
            pos.course = (ord(c) - 33) * 4 or 360
            pos.speed_knots = round(1.08 ** (ord(s) - 33) - 1, 1)
    return pos, body[13:]


def phg_decode(code: str) -> dict[str, float] | None:
    """Decode the 4 characters after ``PHG`` (power, height, gain, directivity)."""
    if len(code) != 4 or not (code[0].isdigit() and code[2].isdigit() and code[3].isdigit()):
        return None
    power = int(code[0]) ** 2
    height = 10 * 2 ** (ord(code[1]) - 48)  # may go past '9' for very tall sites
    gain = int(code[2])
    direction = int(code[3]) * 45
    # Standard APRS range estimate in miles.
    rng = (2 * height * ((power / 10) * (10 ** (gain / 10) / 2)) ** 0.5) ** 0.5
    return {
        "power_w": power,
        "height_ft": height,
        "gain_db": gain,
        "dir_deg": direction,
        "range_mi": round(rng, 1),
    }


def phg_encode(power_w: float, height_ft: float, gain_db: float, dir_deg: int) -> str:
    p = min(9, max(0, round(max(power_w, 0) ** 0.5)))
    h = max(0, round(math.log2(max(height_ft, 10) / 10)))
    g = min(9, max(0, round(gain_db)))
    d = min(8, max(0, round(dir_deg / 45))) if dir_deg else 0
    return f"PHG{p}{chr(48 + h)}{g}{d}"


_WX_FIELDS = {"g": 3, "t": 3, "r": 3, "p": 3, "P": 3, "h": 2, "b": 5, "L": 3, "l": 3, "s": 3, "#": 3}
_WX_WIND_RE = re.compile(r"^([\d. ]{3})/([\d. ]{3})")
_WX_WIND_PL_RE = re.compile(r"^c([\d. ]{3})s([\d. ]{3})")


def finite(raw: str, default: float = 0.0) -> float:
    """``raw`` as a number, or ``default``.  Text such as "nan" and "inf" is a float to Python
    but cannot be stored (JSON has no such values), so it counts as not a number."""
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) else default


def clean_text(text: str) -> str:
    """Text that can be stored: a zero byte (some radios send them in binary add-ons) is
    replaced, keeping every other character where it was."""
    return text.replace("\x00", "\ufffd") if "\x00" in text else text


def _wx_num(raw: str) -> float | None:
    raw = raw.strip()
    if not raw or set(raw) <= {".", " "}:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def parse_weather(data: str, *, positionless: bool = False) -> tuple[dict[str, float] | None, str]:
    """Parse APRS weather data. Returns (fields, leftover comment)."""
    wx: dict[str, float] = {}
    m = (_WX_WIND_PL_RE if positionless else _WX_WIND_RE).match(data)
    pos = 0
    if m:
        d, sp = _wx_num(m.group(1)), _wx_num(m.group(2))
        if d is not None:
            wx["wind_dir"] = d
        if sp is not None:
            wx["wind_mph"] = sp
        pos = m.end()
    seen: set[str] = set()
    while pos < len(data) and data[pos] in _WX_FIELDS and data[pos] not in seen:
        key, width = data[pos], _WX_FIELDS[data[pos]]
        raw = data[pos + 1 : pos + 1 + width]
        if len(raw) < width or not all(c.isdigit() or c in ".- " for c in raw):
            break
        seen.add(key)
        pos += 1 + width
        v = _wx_num(raw)
        if v is None:
            continue
        if key == "g":
            wx["gust_mph"] = v
        elif key == "t":
            wx["temp_f"] = v
        elif key == "r":
            wx["rain_1h_in"] = v / 100
        elif key == "p":
            wx["rain_24h_in"] = v / 100
        elif key == "P":
            wx["rain_midnight_in"] = v / 100
        elif key == "h":
            wx["humidity"] = 100.0 if v == 0 else v
        elif key == "b":
            wx["pressure_mb"] = v / 10
        elif key == "L":
            wx["luminosity"] = v
        elif key == "l":
            wx["luminosity"] = v + 1000
    if not seen and not m:
        return None, data.strip()
    # Drop readings from broken sensors (e.g. 255 mph wind, 327 F).
    limits = {
        "wind_dir": (0, 360), "wind_mph": (0, 250), "gust_mph": (0, 250), "temp_f": (-130, 160),
        "humidity": (1, 100), "pressure_mb": (800, 1100), "rain_1h_in": (0, 9.99),
    }  # fmt: skip
    wx = {k: v for k, v in wx.items() if k not in limits or limits[k][0] <= v <= limits[k][1]}
    return (wx or None), data[pos:].strip()


def _parse_telemetry(pkt: AprsPacket, info: str) -> None:
    """``T#seq,a1,a2,a3,a4,a5,bbbbbbbb[comment]``."""
    parts = info[2:].split(",")
    if len(parts) < 2:
        raise AprsError("malformed telemetry")
    analog: list[float] = []
    for raw in parts[1:6]:
        analog.append(finite(raw))
    bits, comment = "", ""
    if len(parts) > 6:
        tail = ",".join(parts[6:])
        bits = "".join(c for c in tail[:8] if c in "01")
        comment = tail[len(bits) :].strip() if len(bits) == 8 else ""
    pkt.type = "telemetry"
    pkt.telemetry = {"seq": parts[0].strip()[:8], "analog": analog, "bits": bits}
    pkt.comment = comment


_TLM_DEF_RE = re.compile(r"^(PARM|UNIT|EQNS|BITS)\.(.*)$")


# Area objects (APRS 1.0.1 ch. 11): symbol \l, then "Tyy/Cxx" where T is the
# shape, yy/xx are square roots of the lat/lon extent in 1/100 degree and the
# colour is "/0".."/9" or "10".."15". Lines may add a "{w}" corridor width (miles).
_AREA_RE = re.compile(r"^(\d)(\d\d)(/\d|1[0-5])(\d\d)(?:\{(\d{1,3})\})?")
_AREA_SHAPES = {0: "circle", 1: "line", 2: "ellipse", 3: "triangle", 4: "box", 6: "line"}
AREA_COLORS = [
    "#1a1a1a", "#2a78d6", "#1e9e4a", "#14a3b8", "#d93025", "#a13fd0", "#d9a400", "#8a8f98",
    "#000000", "#1b4f8f", "#146a32", "#0e6e7c", "#96211a", "#6c2a8c", "#927000", "#5c6068",
]  # fmt: skip
AREA_COLOR_NAMES = [
    "black", "blue", "green", "cyan", "red", "violet", "yellow", "gray",
    "dark black", "dark blue", "dark green", "dark cyan",
    "dark red", "dark violet", "dark yellow", "dark gray",
]  # fmt: skip

# Multiline objects (the APRS-IS weather servers' polygons and lines):
# " }" style, 0 = closed polygon / 1 = open line, scale, lat/lon offset pairs, "{" sequence.
_MULTILINE_RE = re.compile(r" ?\}([a-l])([01])([!-z])((?:[!-z]{2}){2,})\{([!-~]{0,5})\s*$")
_MULTILINE_COLORS = ["#d93025", "#d9a400", "#2a78d6", "#1e9e4a"]
_MULTILINE_COLOR_NAMES = ["red", "yellow", "blue", "green"]
_MULTILINE_STYLES = ["solid", "dashed", "double"]


def _ellipse(lat: float, lon: float, dlat: float, dlon: float, steps: int = 48) -> list[list[float]]:
    """Outline of the ellipse inscribed in the box that runs south and east of (lat, lon)."""
    clat, clon = lat - dlat / 2, lon + dlon / 2
    return [
        [
            round(clat + dlat / 2 * math.sin(2 * math.pi * i / steps), 5),
            round(clon + dlon / 2 * math.cos(2 * math.pi * i / steps), 5),
        ]
        for i in range(steps)
    ]


def parse_area(pos: Position, rest: str) -> tuple[dict[str, Any] | None, str]:
    """Decode an area-object descriptor at the start of ``rest`` (symbol ``\\l``)."""
    m = _AREA_RE.match(rest)
    if not m or pos.symbol_table != "\\" or pos.symbol_code != "l":
        return None, rest
    kind = int(m.group(1))
    shape = _AREA_SHAPES.get(kind % 5 if kind not in (1, 6) else kind)
    if shape is None:
        return None, rest
    dlat = int(m.group(2)) ** 2 / 100
    dlon = int(m.group(4)) ** 2 / 100
    color = int(m.group(3).lstrip("/"))
    lat, lon = pos.lat, pos.lon
    s, e = lat - dlat, lon + dlon
    if shape == "line":
        # Type 1 runs down to the right, type 6 down to the left.
        points = [[lat, lon], [s, e if kind == 1 else lon - dlon]]
    elif shape == "box":
        points = [[lat, lon], [lat, e], [s, e], [s, lon]]
    elif shape == "triangle":
        points = [[lat, lon + dlon / 2], [s, e], [s, lon]]
    else:
        points = _ellipse(lat, lon, dlat, dlon)
    area: dict[str, Any] = {
        "format": "area",
        "shape": shape,
        "kind": "line" if shape == "line" else "polygon",
        "points": [[round(a, 5), round(b, 5)] for a, b in points],
        "color": AREA_COLORS[color],
        "color_name": AREA_COLOR_NAMES[color],
        "style": "solid",
        "filled": kind in (5, 7, 8, 9),
    }
    if shape == "line" and m.group(5):
        area["corridor_mi"] = int(m.group(5))
    return area, rest[m.end() :]


def parse_multiline(pos: Position, rest: str) -> tuple[dict[str, Any] | None, str]:
    """Decode a multiline polygon/line from the end of a comment."""
    m = _MULTILINE_RE.search(rest)
    if not m:
        return None, rest
    style = ord(m.group(1)) - ord("a")
    # Degrees per unit; offsets run -45..+44 with longitude counted westward.
    scale = 10 ** ((ord(m.group(3)) - 33) / 20) * 0.0001
    raw = m.group(4)
    points = [
        [
            round(pos.lat + (ord(raw[i]) - 78) * scale, 5),
            round(pos.lon - (ord(raw[i + 1]) - 78) * scale, 5),
        ]
        for i in range(0, len(raw), 2)
    ]
    closed = m.group(2) == "0"
    if closed and len(points) > 3 and points[0] == points[-1]:
        points.pop()
    area: dict[str, Any] = {
        "format": "multiline",
        "shape": "polygon" if closed else "line",
        "kind": "polygon" if closed else "line",
        "points": points,
        "color": _MULTILINE_COLORS[style // 3],
        "color_name": _MULTILINE_COLOR_NAMES[style // 3],
        "style": _MULTILINE_STYLES[style % 3],
        "filled": False,
        "seq": m.group(5),
    }
    return area, rest[: m.start()]


def encode_multiline(
    lat: float,
    lon: float,
    points: list[tuple[float, float]],
    closed: bool = True,
    style: str = "a",
    seq: str = "",
) -> str:
    """Build the multiline suffix for an object at (lat, lon); at most ~20 points fit."""
    span = max(max(abs(a - lat), abs(b - lon)) for a, b in points)
    code = max(33, min(122, 33 + math.ceil(20 * math.log10(max(span, 1e-6) / 44 / 0.0001))))
    scale = 10 ** ((code - 33) / 20) * 0.0001
    out = f" }}{style}{'0' if closed else '1'}{chr(code)}"
    for a, b in points:
        dy = max(-45, min(44, round((a - lat) / scale)))
        dx = max(-45, min(44, round((lon - b) / scale)))
        out += chr(78 + dy) + chr(78 + dx)
    return out + "{" + seq[:5]


def encode_area(
    shape: str, dlat: float, dlon: float, color: int = 4, filled: bool = False, left: bool = False
) -> str:
    """Area descriptor for an object comment: extents in degrees south and east of its position."""
    base = {"circle": 0, "line": 1, "ellipse": 2, "triangle": 3, "box": 4}[shape]
    kind = 6 if shape == "line" and left else base + 5 if filled and shape != "line" else base
    yy = max(0, min(99, round(math.sqrt(dlat * 100))))
    xx = max(0, min(99, round(math.sqrt(dlon * 100))))
    cc = f"/{color}" if color < 10 else f"{color:02d}"
    return f"{kind}{yy:02d}{cc}{xx:02d}"


# Storm data (APRS 1.0.1 ch. 12): after course/speed on a hurricane symbol,
# "/TS" "/HC" or "/TD", then sustained wind, gusts (knots), central pressure (mb)
# and the radii (nautical miles) of hurricane, tropical-storm and gale winds.
_STORM_RE = re.compile(
    r"^/(TS|HC|TD)(?:/(\d{3}))?(?:\^(\d{3}))?(?:/(\d{4}))?(?:>(\d{3}))?(?:&(\d{3}))?(?:%(\d{3}))?"
)
STORM_TYPES = {"TS": "Tropical storm", "HC": "Hurricane", "TD": "Tropical depression"}
_STORM_RINGS = [
    ("r_hurricane_nm", "hurricane-force winds", "#d93025"),
    ("r_tropical_nm", "tropical-storm-force winds", "#e07b00"),
    ("r_gale_nm", "gale-force winds", "#2a78d6"),
]


def _circle(lat: float, lon: float, radius_nm: float, steps: int = 48) -> list[list[float]]:
    dlat = radius_nm / 60
    dlon = dlat / max(0.05, math.cos(math.radians(lat)))
    return [
        [
            round(lat + dlat * math.sin(2 * math.pi * i / steps), 5),
            round(lon + dlon * math.cos(2 * math.pi * i / steps), 5),
        ]
        for i in range(steps)
    ]


def parse_storm(pos: Position, rest: str) -> tuple[dict[str, Any] | None, str]:
    """Decode storm data at the start of ``rest`` (hurricane symbol, after course/speed)."""
    m = _STORM_RE.match(rest)
    if not m or pos.symbol_code != "@":
        return None, rest
    keys = ["wind_kt", "gust_kt", "pressure_mb", "r_hurricane_nm", "r_tropical_nm", "r_gale_nm"]
    storm: dict[str, Any] = {"type": m.group(1), "type_name": STORM_TYPES[m.group(1)]}
    storm |= {k: int(v) for k, v in zip(keys, m.groups()[1:], strict=True) if v is not None}
    rings = [
        {"label": label, "nm": storm[key], "color": color, "points": _circle(pos.lat, pos.lon, storm[key])}
        for key, label, color in _STORM_RINGS
        if storm.get(key)
    ]
    widest = max(rings, key=lambda r: r["nm"], default=None)
    area: dict[str, Any] = {
        "format": "storm",
        "shape": "storm",
        "kind": "rings",
        "points": widest["points"] if widest else [],
        "rings": rings,
        "storm": storm,
        "color": "#d93025",
        "color_name": "red",
        "style": "solid",
        "filled": False,
    }
    return area, rest[m.end() :]


def encode_storm(
    kind: str,
    wind_kt: int,
    gust_kt: int | None = None,
    pressure_mb: int | None = None,
    r_hurricane_nm: int | None = None,
    r_tropical_nm: int | None = None,
    r_gale_nm: int | None = None,
) -> str:
    """Storm data to follow a ``CSE/SPD`` extension, e.g. ``/HC/090^110/0965>040&120``."""
    out = f"/{kind}/{wind_kt:03d}"
    for prefix, value, width in (
        ("^", gust_kt, 3), ("/", pressure_mb, 4), (">", r_hurricane_nm, 3),
        ("&", r_tropical_nm, 3), ("%", r_gale_nm, 3),
    ):  # fmt: skip
        if value is not None:
            out += f"{prefix}{value:0{width}d}"
    return out


def _extract_extensions(pkt: AprsPacket, pos: Position, rest: str) -> str:
    shape, rest = parse_multiline(pos, rest)
    if shape is None:
        shape, rest = parse_area(pos, rest)
    pkt.area = shape
    if pos.symbol_code == "_":
        wx, leftover = parse_weather(rest)
        if wx:
            pkt.weather = wx
            return leftover
    if rest.startswith("PHG"):
        phg = phg_decode(rest[3:7])
        if phg:
            pos.phg = phg
            rest = rest[7:].lstrip("/")
    m = _CSE_SPD_RE.match(rest)
    if m and pos.course is None and pos.symbol_code != "_":
        course, speed = int(m.group(1)), int(m.group(2))
        if 0 < course <= 360:
            pos.course = course
        pos.speed_knots = float(speed)
        rest = rest[7:]
        storm, rest = parse_storm(pos, rest)
        if storm:
            pkt.area = storm
    a = _ALT_RE.search(rest)
    if a:
        pos.altitude_ft = float(a.group(1))
        rest = rest[: a.start()] + rest[a.end() :]
    return rest.strip()


def _parse_object(pkt: AprsPacket, info: str) -> None:
    if len(info) < 18 or info[10] not in "*_":
        raise AprsError("malformed object")
    pkt.type = "object"
    pkt.name = info[1:10].rstrip()
    pkt.alive = info[10] == "*"
    _parse_position_body(pkt, info[18:])


def _parse_item(pkt: AprsPacket, info: str) -> None:
    end = next((i for i in range(4, min(11, len(info))) if info[i] in "!_"), -1)
    if end < 0:
        raise AprsError("malformed item")
    pkt.type = "item"
    pkt.name = info[1:end]
    pkt.alive = info[end] == "!"
    _parse_position_body(pkt, info[end + 1 :])


def _parse_message(pkt: AprsPacket, info: str) -> None:
    if len(info) < 11 or info[10] != ":":
        raise AprsError("malformed message")
    addressee = info[1:10].strip()
    body = info[11:]
    pkt.addressee = addressee
    upper = addressee.upper()
    if upper.startswith("BLN") and len(upper) >= 4:
        pkt.type = "bulletin"
        pkt.bulletin_id = upper[3]
        pkt.bulletin_group = upper[4:].strip() or None
        pkt.text = body.strip()
        return
    m = _ACKREJ_RE.match(body)
    if m:
        pkt.type = m.group(1)
        pkt.msgno = m.group(2)
        return
    d = _TLM_DEF_RE.match(body.strip())
    if d:
        # Telemetry definition for the station named in the addressee.
        pkt.type = "telemetry-def"
        pkt.telemetry = {"def": d.group(1), "values": [v.strip() for v in d.group(2).split(",")]}
        return
    pkt.type = "message"
    text = body
    if "{" in body:
        text, tail = body.rsplit("{", 1)
        msgno, _, reply_ack = tail.partition("}")
        pkt.msgno = msgno.strip()[:5] or None
        pkt.reply_ack = reply_ack.strip()[:5] or None
    pkt.text = text.rstrip()


_MICE_STATUS = {
    "111": "Off duty", "110": "En route", "101": "In service", "100": "Returning",
    "011": "Committed", "010": "Special", "001": "Priority", "000": "Emergency",
}  # fmt: skip


def _mic_e_status(dest: str) -> str:
    """Mic-E message bits live in the first three destination characters."""
    bits = "".join("1" if ("A" <= c <= "K" or "P" <= c <= "Z") else "0" for c in dest[:3])
    if any("A" <= c <= "K" for c in dest[:3]):
        return f"Custom {int(bits, 2)}"
    return _MICE_STATUS[bits]


def _mic_e_digit(c: str) -> int:
    if "0" <= c <= "9":
        return ord(c) - ord("0")
    if "A" <= c <= "J":
        return ord(c) - ord("A")
    if "P" <= c <= "Y":
        return ord(c) - ord("P")
    if c in "KLZ":
        return 0  # ambiguity
    raise AprsError("invalid Mic-E destination")


def _parse_mic_e(pkt: AprsPacket, info: str) -> None:
    dest = pkt.dest.split("-")[0].upper()
    if len(dest) != 6 or len(info) < 9:
        raise AprsError("malformed Mic-E")
    d = [_mic_e_digit(c) for c in dest]
    lat = d[0] * 10 + d[1] + (d[2] * 10 + d[3] + (d[4] * 10 + d[5]) / 100) / 60
    if not ("P" <= dest[3] <= "Z"):
        lat = -lat
    lon_offset = 100 if "P" <= dest[4] <= "Z" else 0
    west = "P" <= dest[5] <= "Z"

    b = [ord(c) - 28 for c in info[1:7]]
    deg = b[0] + lon_offset
    if 180 <= deg <= 189:
        deg -= 80
    elif 190 <= deg <= 199:
        deg -= 190
    minutes = b[1] - 60 if b[1] >= 60 else b[1]
    lon = deg + (minutes + b[2] / 100) / 60
    if west:
        lon = -lon
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise AprsError("Mic-E position out of range")

    speed = b[3] * 10 + b[4] // 10
    if speed >= 800:
        speed -= 800
    course = (b[4] % 10) * 100 + b[5]
    if course >= 400:
        course -= 400

    pos = Position(lat, lon, info[8], info[7])
    if 0 < course <= 360:
        pos.course = course
    pos.speed_knots = float(speed)
    comment = info[9:]
    # Radio type: first comment char and (for newer radios) a 1-2 char suffix.
    # Kept in pkt.extra for device identification (see app/services/devices.py).
    from app.services.devices import MICE_SUFFIXES  # local import: no cycle at module load

    mtype = comment[:1] if comment[:1] in (" ", ">", "]", "`", "'") else ""
    pkt.extra["mice_type"] = mtype
    if mtype:
        comment = comment[1:]
    # Optional altitude: 3 base91 chars followed by '}' (metres, offset 10000)
    alt = re.search(r"([!-{]{3})\}", comment[:4])
    if alt:
        pos.altitude_ft = round((_b91(alt.group(1)) - 10000) * 3.28084)
        comment = comment[: alt.start()] + comment[alt.end() :]
    for suffix in sorted(MICE_SUFFIXES.get(mtype, {}), key=len, reverse=True):
        if comment.endswith(suffix):
            pkt.extra["mice_suffix"] = suffix
            if suffix:
                comment = comment[: -len(suffix)]
            break
    pkt.extra["mice_status"] = _mic_e_status(dest)
    pkt.type = "position"
    pkt.messaging = True
    pkt.position = pos
    pkt.comment = comment.strip()


# --------------------------------------------------------------------------
# Encoding
# --------------------------------------------------------------------------

_FORBIDDEN_MSG_CHARS = str.maketrans("", "", "|~{")


def sanitize_text(text: str, limit: int = MAX_MESSAGE_TEXT) -> str:
    """Strip characters APRS forbids in message text and clamp the length."""
    text = "".join(c for c in text if c.isprintable()).translate(_FORBIDDEN_MSG_CHARS)
    return text.strip()[:limit]


def split_text(text: str, limit: int = MAX_MESSAGE_TEXT) -> list[str]:
    """Split long text into APRS-sized chunks on word boundaries."""
    text = "".join(c for c in text if c.isprintable()).translate(_FORBIDDEN_MSG_CHARS)
    words = text.split()
    chunks: list[str] = []
    cur = ""
    for w in words:
        while len(w) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(w[:limit])
            w = w[limit:]
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= limit:
            cur += " " + w
        else:
            chunks.append(cur)
            cur = w
    if cur:
        chunks.append(cur)
    return chunks


def format_lat(lat: float) -> str:
    hemi = "N" if lat >= 0 else "S"
    total = round(abs(lat) * 6000)  # hundredths of a minute
    deg, rem = divmod(total, 6000)
    return f"{deg:02d}{rem // 100:02d}.{rem % 100:02d}{hemi}"


def format_lon(lon: float) -> str:
    hemi = "E" if lon >= 0 else "W"
    total = round(abs(lon) * 6000)
    deg, rem = divmod(total, 6000)
    return f"{deg:03d}{rem // 100:02d}.{rem % 100:02d}{hemi}"


def _addressee(call: str) -> str:
    call = call.strip().upper()
    if not call or len(call) > 9:
        raise AprsError("addressee must be 1-9 characters")
    return call.ljust(9)


def encode_message(to: str, text: str, msgno: str | None = None) -> str:
    body = sanitize_text(text)
    if not body:
        raise AprsError("message text is empty")
    out = f":{_addressee(to)}:{body}"
    if msgno:
        out += "{" + msgno[:5]
    return out


def encode_ack(to: str, msgno: str) -> str:
    return f":{_addressee(to)}:ack{msgno[:5]}"


def encode_bulletin(bln_id: str, text: str, group: str | None = None) -> str:
    bln_id = bln_id.strip().upper()
    if len(bln_id) != 1 or not bln_id.isalnum():
        raise AprsError("bulletin id must be a single character 0-9 or A-Z")
    group = (group or "").strip().upper()
    if len(group) > 5:
        raise AprsError("bulletin group must be at most 5 characters")
    body = sanitize_text(text)
    if not body:
        raise AprsError("bulletin text is empty")
    return f":{_addressee('BLN' + bln_id + group)}:{body}"


def encode_object(
    name: str,
    lat: float,
    lon: float,
    symbol_table: str,
    symbol_code: str,
    comment: str = "",
    *,
    alive: bool = True,
    when: datetime | None = None,
) -> str:
    if not 1 <= len(name) <= 9 or not all(" " <= c <= "~" for c in name):
        raise AprsError("object name must be 1-9 printable ASCII characters")
    if len(symbol_table) != 1 or len(symbol_code) != 1:
        raise AprsError("symbol table and code must be single characters")
    when = when or datetime.now(UTC)
    ts = when.astimezone(UTC).strftime("%d%H%Mz")
    flag = "*" if alive else "_"
    comment = "".join(c for c in comment if c.isprintable())[:MAX_OBJECT_COMMENT]
    return (
        f";{name.ljust(9)}{flag}{ts}{format_lat(lat)}{symbol_table}"
        f"{format_lon(lon)}{symbol_code}{comment}"
    )
