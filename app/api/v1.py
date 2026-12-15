"""Read-only API for other programs: everything this station has heard.

    GET /api/v1                 what is here, and a few counts
    GET /api/v1/stations        stations heard
    GET /api/v1/objects         objects and items heard
    GET /api/v1/stations/{name} one station, object or item (optionally with its track)
    GET /api/v1/messages        messages heard (to us, and overheard between others)
    GET /api/v1/messages.atom   the same messages as a feed, for a feed reader
    GET /api/v1/bulletins       bulletins, announcements and group bulletins heard
    GET /api/v1/links           which stations reached each other by radio, and how well
    GET /api/v1/packets         the raw packets, newest first
    GET /api/v1/heard/heatmap.png  where a radio hears from, as a picture

Nothing here changes anything or transmits. The addresses and field names under /api/v1
are meant to stay as they are; the unversioned /api/... addresses belong to the web page
and change with it. See docs/api.md.
"""

from __future__ import annotations

import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import schemas
from app.api.deps import get_session, get_station, get_tiles
from app.core.db import utcnow, via_is
from app.models import Bulletin, Message, Packet, Station, TrackPoint
from app.services import heatmap
from app.services.packet_info import haversine_km
from app.services.station import AprsStation, dump
from app.services.tilecache import TileManager

API_VERSION = "1.0"
MAX_LIMIT = 5000

_SINCE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhd])$")
_SINCE_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def require_key(request: Request, key: str | None = None) -> None:
    """Refuse the request unless it carries API_KEY, when one is set: in the X-API-Key header,
    as ?key=, or as a bearer token (which is how Prometheus sends one)."""
    wanted = request.app.state.station.settings.api_key.strip()
    if not wanted:
        return
    given = request.headers.get("x-api-key") or key or ""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if not given and scheme.lower() == "bearer":
        given = token.strip()
    if not secrets.compare_digest(given.encode(), wanted.encode()):
        raise HTTPException(
            401,
            "this needs the API key: send it as the X-API-Key header, as ?key=, or as a bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _guard(request: Request, response: Response, key: Annotated[str | None, Query()] = None) -> None:
    """Optional key (API_KEY) and optional cross-origin access (API_CORS_ORIGINS) for /api/v1."""
    settings = request.app.state.station.settings
    require_key(request, key)
    allowed = [o.strip() for o in settings.api_cors_origins.split(",") if o.strip()]
    origin = request.headers.get("origin")
    if origin and ("*" in allowed or origin in allowed):
        response.headers["Access-Control-Allow-Origin"] = "*" if "*" in allowed else origin
        response.headers["Vary"] = "Origin"


router = APIRouter(prefix="/api/v1", tags=["v1"], dependencies=[Depends(_guard)])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
StationDep = Annotated[AprsStation, Depends(get_station)]
TilesDep = Annotated[TileManager, Depends(get_tiles)]
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT, description=f"most items to return (1 to {MAX_LIMIT})")]
Since = Annotated[
    str | None,
    Query(description="only what was heard since then: an age such as 30m, 6h or 2d, or an ISO time"),
]
Via = Annotated[str | None, Query(description="only these connections: ids, comma separated")]


def _since(value: str | None) -> datetime | None:
    if value is None or not value.strip():
        return None
    text = value.strip()
    m = _SINCE_RE.match(text.lower())
    if m:
        return utcnow() - timedelta(seconds=float(m.group(1)) * _SINCE_UNITS[m.group(2)])
    # A "+" written into an address arrives as a space: "...T04:00:00 00:00" means "+00:00".
    text = re.sub(r" (\d\d:?\d\d)$", r"+\1", text)
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(
            422, "since: give an age such as 30m, 6h or 2d, or an ISO time such as 2026-11-25T14:00:00Z"
        ) from None
    return when if when.tzinfo else when.replace(tzinfo=utcnow().tzinfo)


def _pair(value: str, name: str, count: int) -> list[float]:
    try:
        numbers = [float(x) for x in value.split(",")]
    except ValueError:
        numbers = []
    if len(numbers) != count:
        raise HTTPException(422, f"{name}: give {count} numbers separated by commas")
    return numbers


def _ids(via: str | None) -> list[str]:
    return [v.strip() for v in (via or "").split(",") if v.strip()]


def _heard_on(column: Any, via: str | None) -> Any | None:
    """A condition for "heard on one of these connections", or None when no connection was named."""
    ids = _ids(via)
    return via_is(column, ids) if ids else None


def _page(items: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"generated": utcnow().isoformat(), "count": len(items), **extra, "items": items}


def _station_out(st: Station, km: float | None) -> dict[str, Any]:
    out = dump(schemas.StationOut, st)
    out.pop("id", None)
    for key in ("first_heard", "last_heard"):  # the same UTC form as every other time in this API
        if isinstance(out.get(key), str) and out[key].endswith("Z"):
            out[key] = out[key][:-1] + "+00:00"
    if km is not None:
        out["distance_km"] = round(km, 2)
    return out


def _geojson(items: list[dict[str, Any]]) -> dict[str, Any]:
    features = [
        {
            "type": "Feature",
            "id": item["name"],
            "geometry": {"type": "Point", "coordinates": [item["lon"], item["lat"]]},
            "properties": {k: v for k, v in item.items() if k not in ("lat", "lon")},
        }
        for item in items
        if item.get("lat") is not None and item.get("lon") is not None
    ]
    return {"type": "FeatureCollection", "features": features}


async def _positions(
    s: AsyncSession,
    station: AprsStation,
    kinds: tuple[str, ...],
    *,
    since: str | None,
    near: str | None,
    km: float | None,
    bbox: str | None,
    q: str | None,
    source: str | None,
    via: str | None,
    include_own: bool,
    include_killed: bool,
    has: str | None,
    sort: str,
    limit: int,
    fmt: str,
) -> dict[str, Any]:
    query = select(Station).where(Station.kind.in_(kinds))
    when = _since(since)
    if when is not None:
        query = query.where(Station.last_heard >= when)
    if not include_own:
        query = query.where(Station.local.is_(False))
    if not include_killed:
        query = query.where(Station.alive.is_(True))
    if q:
        query = query.where(func.upper(Station.name).contains(q.strip().upper()))
    if source:
        query = query.where(func.upper(Station.source) == source.strip().upper())
    if has == "position":
        query = query.where(Station.lat.is_not(None))
    elif has == "weather":
        query = query.where(Station.weather.is_not(None))
    elif has == "telemetry":
        query = query.where(Station.telemetry.is_not(None))
    if bbox:
        west, south, east, north = _pair(bbox, "bbox (west,south,east,north)", 4)
        query = query.where(Station.lat.between(south, north), Station.lon.between(west, east))

    cfg = station.cfg
    centre: tuple[float, float] | None = None
    if near:
        lat, lon = _pair(near, "near (lat,lon)", 2)
        centre = (lat, lon)
    elif cfg.beacon_lat is not None and cfg.beacon_lon is not None:
        centre = (cfg.beacon_lat, cfg.beacon_lon)  # distances are from our own position
    if near is None and (km is not None or sort == "distance") and centre is None:
        raise HTTPException(422, "km and sort=distance need near=lat,lon (this station has no position set)")

    rows = list((await s.execute(query.order_by(Station.last_heard.desc()))).scalars())
    wanted = set(_ids(via))
    items: list[dict[str, Any]] = []
    for st in rows:
        if wanted and not wanted & set(st.heard_on or {}):
            continue
        dist = None
        if centre is not None and st.lat is not None and st.lon is not None:
            dist = haversine_km(centre[0], centre[1], st.lat, st.lon)
        if km is not None and (dist is None or dist > km):
            continue
        items.append(_station_out(st, dist))
    if sort == "name":
        items.sort(key=lambda i: i["name"])
    elif sort == "distance":
        items.sort(key=lambda i: (i.get("distance_km") is None, i.get("distance_km") or 0.0))
    total = len(items)
    items = items[:limit]
    if fmt == "geojson":
        return _geojson(items)
    return _page(items, total=total)


PosSort = Annotated[
    str, Query(pattern="^(recent|name|distance)$", description="recent (default), name or distance")
]
PosFormat = Annotated[str, Query(pattern="^(json|geojson)$", description="json (default) or geojson")]
Has = Annotated[
    str | None,
    Query(
        pattern="^(position|weather|telemetry)$",
        description="only those with a position, weather or telemetry",
    ),
]


@router.get("")
async def index(s: SessionDep, station: StationDep) -> dict[str, Any]:
    """What this API offers, and how much this station currently holds."""

    async def count(*where: Any) -> int:
        return int((await s.execute(select(func.count()).select_from(Station).where(*where))).scalar_one())

    cfg = station.cfg
    return {
        "name": "aprs-web-client",
        "api_version": API_VERSION,
        "callsign": station.mycall,
        "position": {"lat": cfg.beacon_lat, "lon": cfg.beacon_lon} if cfg.beacon_lat is not None else None,
        "generated": utcnow().isoformat(),
        "connections": [
            {"id": t["id"], "name": t["name"], "kind": t["kind"], "connected": t["connected"]}
            for t in station.tnc_status()
        ],
        "counts": {
            "stations": await count(Station.kind == "station", Station.local.is_(False)),
            "objects": await count(Station.kind.in_(("object", "item")), Station.local.is_(False)),
            "messages": int((await s.execute(select(func.count()).select_from(Message))).scalar_one()),
            "bulletins": int(
                (
                    await s.execute(
                        select(func.count()).select_from(Bulletin).where(Bulletin.local.is_(False))
                    )
                ).scalar_one()
            ),
        },
        "endpoints": {
            "stations": "/api/v1/stations",
            "objects": "/api/v1/objects",
            "one station or object": "/api/v1/stations/{name}",
            "messages": "/api/v1/messages",
            "messages as a feed (Atom)": "/api/v1/messages.atom",
            "bulletins": "/api/v1/bulletins",
            "links": "/api/v1/links",
            "packets": "/api/v1/packets",
            "heat map of what a radio hears (PNG)": "/api/v1/heard/heatmap.png",
        },
        "documentation": "docs/api.md in the project; interactive at /docs",
    }


@router.get("/stations")
async def stations(
    s: SessionDep,
    station: StationDep,
    since: Since = None,
    near: Annotated[
        str | None, Query(description="measure distance from lat,lon (default: our position)")
    ] = None,
    km: Annotated[float | None, Query(gt=0, le=20000, description="only within this many km")] = None,
    bbox: Annotated[str | None, Query(description="only inside west,south,east,north")] = None,
    q: Annotated[str | None, Query(max_length=16, description="callsign contains this")] = None,
    via: Via = None,
    has: Has = None,
    include_own: Annotated[bool, Query(description="include this station itself")] = False,
    sort: PosSort = "recent",
    limit: Limit = 500,
    format: PosFormat = "json",
) -> dict[str, Any]:
    """Stations heard, most recently heard first."""
    return await _positions(
        s, station, ("station",), since=since, near=near, km=km, bbox=bbox, q=q, source=None, via=via,
        include_own=include_own, include_killed=True, has=has, sort=sort, limit=limit, fmt=format,
    )  # fmt: skip


@router.get("/objects")
async def objects(
    s: SessionDep,
    station: StationDep,
    since: Since = None,
    near: Annotated[
        str | None, Query(description="measure distance from lat,lon (default: our position)")
    ] = None,
    km: Annotated[float | None, Query(gt=0, le=20000, description="only within this many km")] = None,
    bbox: Annotated[str | None, Query(description="only inside west,south,east,north")] = None,
    q: Annotated[str | None, Query(max_length=16, description="name contains this")] = None,
    source: Annotated[str | None, Query(max_length=16, description="only from this sending station")] = None,
    kind: Annotated[
        str | None, Query(pattern="^(object|item)$", description="object or item (default both)")
    ] = None,
    via: Via = None,
    include_own: Annotated[bool, Query(description="include objects this station sends")] = False,
    include_killed: Annotated[bool, Query(description="include objects that were killed")] = False,
    sort: PosSort = "recent",
    limit: Limit = 500,
    format: PosFormat = "json",
) -> dict[str, Any]:
    """Objects and items heard, most recently heard first. Killed ones are left out unless asked for."""
    kinds = (kind,) if kind else ("object", "item")
    return await _positions(
        s, station, kinds, since=since, near=near, km=km, bbox=bbox, q=q, source=source, via=via,
        include_own=include_own, include_killed=include_killed, has=None, sort=sort, limit=limit, fmt=format,
    )  # fmt: skip


@router.get("/stations/{name}")
async def one(
    name: str,
    s: SessionDep,
    station: StationDep,
    track: Annotated[str | None, Query(description="also return where it has been, e.g. track=6h")] = None,
) -> dict[str, Any]:
    """One station, object or item by its name (not case-sensitive)."""
    st = (
        await s.execute(select(Station).where(func.upper(Station.name) == name.strip().upper()))
    ).scalar_one_or_none()
    if st is None:
        raise HTTPException(404, f"{name} has not been heard")
    cfg = station.cfg
    dist = None
    if (
        cfg.beacon_lat is not None
        and cfg.beacon_lon is not None
        and st.lat is not None
        and st.lon is not None
    ):
        dist = haversine_km(cfg.beacon_lat, cfg.beacon_lon, st.lat, st.lon)
    out = _station_out(st, dist)
    if track:
        start = _since(track)
        points = await s.execute(
            select(TrackPoint)
            .where(TrackPoint.station_id == st.id, *([TrackPoint.ts >= start] if start else []))
            .order_by(TrackPoint.ts)
            .limit(MAX_LIMIT)
        )
        out["track"] = [{"ts": p.ts.isoformat(), "lat": p.lat, "lon": p.lon} for p in points.scalars()]
    return out


@dataclass(frozen=True)
class MessageFilter:
    """The options that pick messages, shared by the list and the feed."""

    since: str | None
    direction: str
    call: str | None
    sender: str | None
    to: str | None
    q: str | None
    via: str | None

    def describe(self) -> str:
        """The filter in words, for the feed's subtitle."""
        parts = [
            {
                "heard": "to this station and overheard",
                "in": "to this station",
                "overheard": "overheard between others",
                "out": "sent by this station",
                "all": "heard and sent",
            }[self.direction]
        ]
        if self.call:
            parts.append(f"from or to {self.call.strip().upper()}")
        if self.sender:
            parts.append(f"from {self.sender.strip().upper()}")
        if self.to:
            parts.append(f"to {self.to.strip().upper()}")
        if self.q:
            parts.append(f'text contains "{self.q.strip()}"')
        if self.via:
            parts.append(f"heard on {', '.join(_ids(self.via))}")
        if self.since:
            parts.append(f"since {self.since.strip()}")
        return "; ".join(parts)


_CALL_HELP = "a callsign, or a pattern with * such as K3* or *-9"


def _message_filter(
    since: Since = None,
    direction: Annotated[
        str,
        Query(
            pattern="^(heard|in|overheard|out|all)$",
            description="heard = to us and overheard (default); in; overheard; out = sent by us; all",
        ),
    ] = "heard",
    call: Annotated[
        str | None, Query(max_length=16, description=f"sent by or addressed to this: {_CALL_HELP}")
    ] = None,
    sender: Annotated[
        str | None, Query(alias="from", max_length=16, description=f"sent by this: {_CALL_HELP}")
    ] = None,
    to: Annotated[str | None, Query(max_length=16, description=f"addressed to this: {_CALL_HELP}")] = None,
    q: Annotated[str | None, Query(max_length=67, description="text contains this")] = None,
    via: Via = None,
) -> MessageFilter:
    return MessageFilter(since, direction, call, sender, to, q, via)


MessageFilterDep = Annotated[MessageFilter, Depends(_message_filter)]


def _call_is(column: Any, value: str) -> Any:
    """A condition for "this callsign", where * in the value stands for anything."""
    wanted = value.strip().upper()
    if "*" not in wanted:
        return func.upper(column) == wanted
    pattern = wanted.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").replace("*", "%")
    return func.upper(column).like(pattern, escape="\\")


async def _messages(s: AsyncSession, f: MessageFilter) -> list[Message]:
    """The messages a filter picks, newest first, at most MAX_LIMIT of them."""
    query = select(Message)
    wanted = {"heard": ("in", "ovh"), "in": ("in",), "overheard": ("ovh",), "out": ("out",)}.get(f.direction)
    if wanted:
        query = query.where(Message.direction.in_(wanted))
    when = _since(f.since)
    if when is not None:
        query = query.where(Message.ts >= when)
    if f.call and f.call.strip():
        query = query.where(or_(_call_is(Message.source, f.call), _call_is(Message.addressee, f.call)))
    if f.sender and f.sender.strip():
        query = query.where(_call_is(Message.source, f.sender))
    if f.to and f.to.strip():
        query = query.where(_call_is(Message.addressee, f.to))
    if f.q and f.q.strip():
        query = query.where(func.upper(Message.text).contains(f.q.strip().upper(), autoescape=True))
    heard_on = _heard_on(Message.via, f.via)
    if heard_on is not None:
        query = query.where(heard_on)
    query = query.order_by(Message.ts.desc(), Message.id.desc()).limit(MAX_LIMIT)
    return list((await s.execute(query)).scalars())


_DIRECTIONS = {"in": "in", "ovh": "overheard", "out": "out"}


@router.get("/messages")
async def messages(s: SessionDep, f: MessageFilterDep, limit: Limit = 500) -> dict[str, Any]:
    """Messages heard, newest first: those addressed to this station and those overheard between others."""
    rows = await _messages(s, f)
    items = [
        {
            "ts": m.ts.isoformat(),
            "direction": _DIRECTIONS.get(m.direction, m.direction),
            "from": m.source,
            "to": m.addressee,
            "text": m.text,
            "msgno": m.msgno,
            "status": m.status,
            "via": m.via,
        }
        for m in rows
    ]
    return _page(items[:limit], total=len(items))


_ATOM = "http://www.w3.org/2005/Atom"
ET.register_namespace("", _ATOM)
# Characters XML 1.0 cannot carry; packets off the air can hold any of them.
_NOT_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _xml_text(value: str) -> str:
    return _NOT_XML.sub("\ufffd", value)


def _feed_id(*parts: object) -> str:
    """A stable id for a feed or one of its entries."""
    return uuid.uuid5(uuid.NAMESPACE_URL, "aprs-web-client:" + ":".join(str(p) for p in parts)).urn


@router.get(
    "/messages.atom",
    response_class=Response,
    responses={200: {"content": {"application/atom+xml": {}}, "description": "the messages, as a feed"}},
)
async def messages_feed(
    request: Request,
    s: SessionDep,
    station: StationDep,
    f: MessageFilterDep,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT, description=f"most entries (1 to {MAX_LIMIT})")] = 100,
) -> Response:
    """The messages as an Atom feed, newest first, for a feed reader or anything else that follows
    feeds. It takes the same options as /api/v1/messages, so one address is one filtered feed."""
    rows = (await _messages(s, f))[:limit]
    # The feed's own address, without the key: readers show it and pass it around.
    kept = [(k, v) for k, v in request.query_params.multi_items() if k != "key"]
    here = str(request.url.replace(query=urlencode(kept)))

    feed = ET.Element(f"{{{_ATOM}}}feed")

    def add(parent: ET.Element, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
        el = ET.SubElement(parent, f"{{{_ATOM}}}{tag}", attrs)
        if text is not None:
            el.text = _xml_text(text)
        return el

    add(feed, "title", f"APRS messages at {station.mycall}")
    add(feed, "subtitle", f.describe())
    add(feed, "id", _feed_id("feed", station.mycall, sorted(kept), limit))
    add(feed, "updated", (rows[0].ts if rows else utcnow()).isoformat())
    add(feed, "link", rel="self", type="application/atom+xml", href=here)
    add(feed, "link", rel="alternate", type="text/html", href=str(request.base_url))
    add(feed, "generator", "aprs-web-client")
    for m in rows:
        entry = add(feed, "entry")
        add(entry, "id", _feed_id("message", station.mycall, m.id))
        add(entry, "title", f"{m.source} \u2192 {m.addressee}: {m.text}")
        add(entry, "updated", m.ts.isoformat())
        add(entry, "published", m.ts.isoformat())
        add(add(entry, "author"), "name", m.source)
        add(entry, "category", term=_DIRECTIONS.get(m.direction, m.direction))
        add(entry, "content", m.text, type="text")
    body = ET.tostring(feed, encoding="utf-8", xml_declaration=True)
    return Response(body, media_type="application/atom+xml; charset=utf-8")


@router.get("/bulletins")
async def bulletins(
    s: SessionDep,
    since: Since = None,
    kind: Annotated[
        str | None,
        Query(
            pattern="^(bulletin|announcement|group)$",
            description="bulletin, announcement or group (default all)",
        ),
    ] = None,
    group: Annotated[str | None, Query(max_length=5, description="only this bulletin group, e.g. WX")] = None,
    source: Annotated[str | None, Query(max_length=16, description="only from this station")] = None,
    via: Via = None,
    include_own: Annotated[bool, Query(description="include bulletins this station sends")] = False,
    limit: Limit = 500,
) -> dict[str, Any]:
    """Bulletins (BLN0-9), announcements (BLNA-Z) and group bulletins heard, most recently heard first."""
    query = select(Bulletin)
    if not include_own:
        query = query.where(Bulletin.local.is_(False))
    when = _since(since)
    if when is not None:
        query = query.where(Bulletin.last_heard >= when)
    if group:
        query = query.where(func.upper(Bulletin.group) == group.strip().upper())
    if source:
        query = query.where(func.upper(Bulletin.source) == source.strip().upper())
    heard_on = _heard_on(Bulletin.via, via)
    if heard_on is not None:
        query = query.where(heard_on)
    rows = list((await s.execute(query.order_by(Bulletin.last_heard.desc()).limit(MAX_LIMIT))).scalars())
    items = []
    for b in rows:
        what = "group" if b.group else "bulletin" if b.bln_id.isdigit() else "announcement"
        if kind and what != kind:
            continue
        items.append(
            {
                "kind": what,
                "id": f"BLN{b.bln_id}{b.group}",
                "line": b.bln_id,
                "group": b.group or None,
                "from": b.source,
                "text": b.text,
                "first_heard": b.first_heard.isoformat(),
                "last_heard": b.last_heard.isoformat(),
                "heard_count": b.heard_count,
                "own": b.local,
                "via": b.via,
            }
        )
    return _page(items[:limit], total=len(items))


@router.get("/links")
async def radio_links(
    s: SessionDep,
    station: StationDep,
    hours: Annotated[float, Query(ge=0.25, le=168, description="how far back to look (default 24)")] = 24,
    via: Via = None,
) -> dict[str, Any]:
    """Which stations have reached each other by radio, worked out from the paths of the packets
    heard in the last ``hours``, with how often and how recently each link carried one."""
    from app.api.routes import link_map

    return dict(await link_map(s, station, hours, via))


@router.get("/packets", response_model=None)
async def packets(
    s: SessionDep,
    since: Since = None,
    source: Annotated[str | None, Query(max_length=16, description="only from this callsign")] = None,
    type: Annotated[
        str | None, Query(max_length=16, description="only this packet type, e.g. position")
    ] = None,
    direction: Annotated[
        str, Query(pattern="^(rx|tx|all)$", description="rx = heard (default), tx, all")
    ] = "rx",
    via: Via = None,
    duplicates: Annotated[bool, Query(description="include copies heard on a second connection")] = False,
    limit: Limit = 200,
    format: Annotated[
        str, Query(pattern="^(json|text)$", description="json (default) or text, one per line")
    ] = "json",
) -> Any:
    """The raw packets, newest first. format=text gives one packet per line in the usual monitor form."""
    query = select(Packet)
    if direction != "all":
        query = query.where(Packet.direction == direction)
    when = _since(since)
    if when is not None:
        query = query.where(Packet.ts >= when)
    if source:
        query = query.where(func.upper(Packet.source) == source.strip().upper())
    if type:
        query = query.where(Packet.ptype == type.strip().lower())
    if not duplicates:
        query = query.where(Packet.duplicate.is_(False))
    heard_on = _heard_on(Packet.via, via)
    if heard_on is not None:
        query = query.where(heard_on)
    kept = list((await s.execute(query.order_by(Packet.id.desc()).limit(limit))).scalars())
    if format == "text":
        lines = [f"{p.source}>{p.dest}{',' + p.path if p.path else ''}:{p.info}" for p in kept]
        return Response("\n".join(lines) + ("\n" if lines else ""), media_type="text/plain; charset=utf-8")
    items = [
        {
            "ts": p.ts.isoformat(),
            "direction": p.direction,
            "source": p.source,
            "dest": p.dest,
            "path": p.path,
            "info": p.info,
            "type": p.ptype,
            "error": p.error,
            "via": p.via,
            "raw": f"{p.source}>{p.dest}{',' + p.path if p.path else ''}:{p.info}",
        }
        for p in kept
    ]
    return _page(items)


Side = Annotated[int, Query(ge=heatmap.MIN_SIZE, le=heatmap.MAX_SIZE, description="pixels")]


@router.get(
    "/heard/heatmap.png",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}, "description": "the heat map, as a PNG picture"}},
)
async def heard_heatmap(
    s: SessionDep,
    station: StationDep,
    tiles: TilesDep,
    conn: Annotated[
        str | None, Query(max_length=16, description="which radio: a connection id (default: the first)")
    ] = None,
    width: Side = heatmap.DEFAULT_SIZE[0],
    height: Side = heatmap.DEFAULT_SIZE[1],
    bbox: Annotated[str | None, Query(description="show this area: west,south,east,north")] = None,
    center: Annotated[str | None, Query(description="or put this in the middle: lat,lon")] = None,
    zoom: Annotated[
        int | None, Query(ge=1, le=16, description="map zoom to go with center (default 10)")
    ] = None,
    months: Annotated[
        int, Query(ge=0, le=600, description="how far back, in calendar months; 0 = everything kept")
    ] = 0,
    layer: Annotated[
        str | None,
        Query(
            alias="map",
            max_length=32,
            description="map underneath: a layer id, or none for a clear background",
        ),
    ] = None,
    theme: Annotated[str, Query(pattern="^(dark|light)$", description="dark (default) or light")] = "dark",
    legend: Annotated[bool, Query(description="draw the scale and the map's credit")] = True,
    home: Annotated[bool, Query(description="mark your own station")] = True,
) -> Response:
    """Everywhere one radio has heard from, as a picture: the map page's Heat map view.

    With no bbox or center it shows everything the radio has heard, with your own position."""
    radios = [t for t in station.cfg.tncs if t.kind == "kiss"]
    radio = next((t for t in radios if conn is None or t.id == conn), None)
    if radio is None:
        raise HTTPException(
            404, "no radio connection with that id" if radios else "this station has no radio"
        )
    known = [str(lay["id"]) for lay in await tiles.layers()]
    if layer is None:
        layer = known[0] if known else "none"
    if layer != "none" and layer not in known:
        raise HTTPException(422, f"map: one of {', '.join([*known, 'none'])}")
    area: tuple[float, float, float, float] | None = None
    if bbox is not None:
        west, south, east, north = _pair(bbox, "bbox", 4)
        if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
            raise HTTPException(
                422, "bbox: west,south,east,north, with west less than east and south less than north"
            )
        area = (west, south, east, north)
    centre: tuple[float, float] | None = None
    if center is not None:
        lat, lon = _pair(center, "center", 2)
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise HTTPException(422, "center: lat,lon")
        centre = (lat, lon)
    png = await heatmap.picture(
        s,
        tiles,
        conn=radio.id,
        name=radio.name,
        range_km=radio.range_km,
        me=station.location(),
        mycall=station.mycall,
        now=utcnow(),
        width=width,
        height=height,
        area=area,
        centre=centre,
        zoom=zoom,
        months=months,
        layer=None if layer == "none" else layer,
        dark=theme == "dark",
        legend=legend,
        home=home,
    )
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "max-age=120"})
