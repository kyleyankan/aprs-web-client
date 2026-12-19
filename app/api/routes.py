import asyncio
import contextlib
from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import schemas
from app.api.deps import get_plugins, get_session, get_station, get_tiles
from app.core.db import utcnow
from app.models import (
    Alert,
    Bulletin,
    LocalObject,
    Message,
    Packet,
    Station,
    TelemetryDef,
    TelemetryReport,
    TrackPoint,
    WeatherReport,
)
from app.plugins.manager import PluginManager
from app.services import aprs, heard, links, stats
from app.services.aprs import AprsError
from app.services.packet_info import analyze, haversine_km, path_hops, used_digis
from app.services.station import AprsStation, TxDisabled
from app.services.station_config import StationConfig, TncConfig
from app.services.tilecache import BBox, TileManager
from app.services.tnc import TncNotConnected

WX_ALERT_PATTERNS = ("NWS%", "SKY%", "CWA%")

router = APIRouter(prefix="/api")
tiles_router = APIRouter()
ws_router = APIRouter()

SessionDep = Annotated[AsyncSession, Depends(get_session)]
StationDep = Annotated[AprsStation, Depends(get_station)]
TilesDep = Annotated[TileManager, Depends(get_tiles)]
PluginsDep = Annotated[PluginManager, Depends(get_plugins)]


def _tx_error(exc: Exception) -> HTTPException:
    if isinstance(exc, TxDisabled):
        return HTTPException(status_code=403, detail=str(exc))
    return HTTPException(status_code=422, detail=str(exc))


@router.get("/status", response_model=schemas.StatusOut)
async def status(station: StationDep, request: Request) -> dict[str, object]:
    st = station.settings
    return {
        **station.status(),
        "build": getattr(request.app.state, "build", ""),
        "map_default_lat": st.map_default_lat,
        "map_default_lon": st.map_default_lon,
        "map_default_zoom": st.map_default_zoom,
    }


@router.post("/tx", response_model=schemas.StatusOut)
async def set_tx(body: schemas.TxSwitchIn, station: StationDep, request: Request) -> dict[str, object]:
    """Operator transmit switch: ``{"enabled": false}`` stops all transmissions."""
    await station.set_tx_paused(not body.enabled)
    return await status(station, request)


# -------------------------------------------------------------------- stats
@router.get("/stats")
async def get_stats(
    s: SessionDep,
    station: StationDep,
    tiles: TilesDep,
    hours: Annotated[float, Query(ge=1, le=168)] = 24,
    via: Annotated[str | None, Query(max_length=200, description="connection ids, comma separated")] = None,
) -> dict[str, object]:
    """Health and channel statistics for the Stats page, optionally limited
    to the packets of some connections."""
    now = utcnow()
    cfg, st = station.cfg, station.settings
    data = await stats.compute(
        s,
        now,
        hours,
        selected=_ids(via),
        connections=[(t.id, t.kind) for t in cfg.tncs],
        baud=st.airtime_baud,
        txdelay_ms=st.airtime_txdelay_ms,
        me=(cfg.beacon_lat, cfg.beacon_lon),
    )
    per_tnc = data.pop("per_connection")
    msg_counts = dict(
        (
            await s.execute(
                select(Message.status, func.count())
                .where(Message.direction == "out", Message.ts >= now - timedelta(hours=hours))
                .group_by(Message.status)
            )
        )
        .tuples()
        .all()
    )
    finished = sum(msg_counts.get(k, 0) for k in ("acked", "failed", "rejected"))
    devices_q = await s.execute(
        select(Station.device, func.count())
        .where(Station.kind == "station", Station.last_heard >= now - timedelta(hours=hours))
        .group_by(Station.device)
    )
    total_packets = (await s.execute(select(func.count()).select_from(Packet))).scalar_one()
    layers = await tiles.layers()
    tncs = station.tnc_status()
    for t in tncs:
        t["rx_packets"] = per_tnc.get(t["id"], 0)
    data |= {
        "tncs": tncs,
        "health": {
            "app_started": station.started_at.isoformat(),
            "tnc_connected": any(t["connected"] for t in tncs),
            "tncs_up": sum(1 for t in tncs if t["connected"]),
            "tncs_enabled": sum(1 for t in tncs if t["enabled"]),
            "tx_enabled": station.tx_configured and not station.tx_paused,
            "tx_paused": station.tx_paused,
            "beacon_enabled": cfg.beacon_enabled,
            "last_beacon": station.last_beacon.isoformat() if station.last_beacon else None,
            "browsers_connected": station.hub.client_count,
            "packets_stored": total_packets,
            "retention_days": st.packet_retention_days,
            "tiles_saved": sum(int(lay["tiles"] or 0) for lay in layers),
            "tiles_bytes": sum(int(lay["bytes"] or 0) for lay in layers),
            "internet_for_tiles": tiles.online,
        },
        "messages": {
            "sent": sum(msg_counts.values()),
            **{k: msg_counts.get(k, 0) for k in ("acked", "pending", "failed", "rejected", "cancelled")},
            "ack_rate_pct": round(100 * msg_counts.get("acked", 0) / finished, 1) if finished else None,
        },
        "devices": [
            {"device": d or "unknown", "stations": n}
            for d, n in sorted(devices_q.tuples(), key=lambda t: -t[1])
        ],
    }
    return data


async def link_map(s: AsyncSession, station: AprsStation, hours: float, via: str | None) -> dict[str, object]:
    """Radio links shown by the packets of the last ``hours`` (see app/services/links.py)."""
    now = utcnow()
    q = (
        select(Packet.source, Packet.path, Packet.ts, Packet.via, func.substr(Packet.info, 1, 1))
        .where(Packet.direction == "rx", Packet.ts >= now - timedelta(hours=hours))
        .limit(300_000)
    )
    wanted = _ids(via)
    rows = [
        (r[0], r[1], r[2], r[3], r[4] or "")
        for r in (await s.execute(q)).tuples()
        if wanted is None or wanted & {v for v in (r[3] or "").split(",") if v}
    ]
    cfg = station.cfg
    where = await s.execute(
        select(Station.name, Station.lat, Station.lon).where(
            Station.kind == "station", Station.lat.is_not(None)
        )
    )
    positions = {
        name.upper(): (lat, lon) for name, lat, lon in where.tuples() if lat is not None and lon is not None
    }
    if cfg.beacon_lat is not None and cfg.beacon_lon is not None:
        positions[station.mycall.upper()] = (cfg.beacon_lat, cfg.beacon_lon)
    return links.compute(
        rows,
        now=now,
        hours=hours,
        mycall=station.mycall,
        radio_ids={t.id for t in cfg.tncs if t.kind == "kiss"},
        positions=positions,
    )


@router.get("/links")
async def get_links(
    s: SessionDep,
    station: StationDep,
    hours: Annotated[float, Query(ge=0.25, le=168)] = 24,
    via: Annotated[str | None, Query(max_length=200, description="connection ids, comma separated")] = None,
) -> dict[str, object]:
    """Which stations have reached each other by radio, and how well, for the map's Links layer."""
    return await link_map(s, station, hours, via)


@router.get("/heard")
async def get_heard(
    s: SessionDep,
    station: StationDep,
    conn: Annotated[str | None, Query(max_length=16, description="a radio connection id")] = None,
    months: Annotated[int, Query(ge=0, le=600, description="calendar months back; 0 = all")] = 12,
) -> dict[str, object]:
    """What one radio has heard and missed: the Heard list on the Stats page."""
    radios = [t for t in station.cfg.tncs if t.kind == "kiss"]
    listing = [
        {"id": t.id, "name": t.name, "band": t.radio_band, "range_km": t.range_km, "enabled": t.enabled}
        for t in radios
    ]
    radio = next((t for t in radios if t.id == conn), None) if conn else (radios[0] if radios else None)
    if radio is None:
        if conn:
            raise HTTPException(404, "No radio connection with that id")
        return {"connections": listing, "conn": None}
    data = await heard.summary(
        s, conn=radio.id, months=months, now=utcnow(), me=station.location(), range_km=radio.range_km
    )
    until = data["tracked_until"]
    behind = (utcnow() - datetime.fromisoformat(until)).total_seconds() if until else 0.0
    return {
        "connections": listing,
        "name": radio.name,
        "band": radio.radio_band,
        "catching_up": behind > 900,
    } | data


@router.get("/heard/cells")
async def get_heard_cells(
    s: SessionDep,
    station: StationDep,
    conn: Annotated[str, Query(max_length=16)],
    west: Annotated[float, Query(ge=-180, le=180)],
    south: Annotated[float, Query(ge=-90, le=90)],
    east: Annotated[float, Query(ge=-180, le=180)],
    north: Annotated[float, Query(ge=-90, le=90)],
    months: Annotated[int, Query(ge=0, le=600)] = 12,
    step: Annotated[int, Query(description="squares merged to a side: 1, 2, 5, 10, 20, 50 or 100")] = 1,
) -> dict[str, object]:
    """Map squares for the Heard from layer: how much one radio heard, and missed, from each."""
    radio = next((t for t in station.cfg.tncs if t.kind == "kiss" and t.id == conn), None)
    if radio is None:
        raise HTTPException(404, "No radio connection with that id")
    if step not in heard.STEPS:
        raise HTTPException(422, f"step must be one of {', '.join(map(str, heard.STEPS))}")
    return await heard.cells(
        s,
        conn=radio.id,
        months=months,
        step=step,
        bounds=(west, south, east, north),
        now=utcnow(),
        me=station.location(),
        range_km=radio.range_km,
    )


def _ids(via: str | None) -> set[str] | None:
    ids = {v.strip() for v in (via or "").split(",") if v.strip()}
    return ids or None


# ------------------------------------------------------------------- config
@router.get("/config")
async def get_config(station: StationDep) -> dict[str, object]:
    return station.config_state()


@router.put("/config")
async def put_config(body: StationConfig, station: StationDep) -> dict[str, object]:
    """Save station settings. Applied immediately; the TNC reconnects if its address changed."""
    await station.update_config(body)
    return station.config_state()


@router.post("/config/test-tnc")
async def test_tnc(body: schemas.TncTestIn) -> dict[str, object]:
    """Check that a KISS TNC accepts TCP connections (connects, then closes)."""
    try:
        t = TncConfig.model_validate({"id": "test", "host": body.host, "port": body.port})
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(t.host, t.port), 5)
    except TimeoutError:
        return {"ok": False, "error": "timed out (host unreachable or port filtered)"}
    except OSError as exc:
        return {"ok": False, "error": exc.strerror or str(exc)}
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return {"ok": True, "error": None}


@router.post("/beacon")
async def beacon_now(station: StationDep, body: schemas.BeaconTestIn | None = None) -> dict[str, object]:
    """Send one beacon now: the saved settings, or (with a body) unsaved values to try out."""
    try:
        trial = None
        if body is not None:
            trial = StationConfig.model_validate(station.cfg.model_dump() | body.model_dump())
        sent = await station.beacon_now(trial)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except TxDisabled as exc:
        raise _tx_error(exc) from exc
    except TncNotConnected as exc:
        raise HTTPException(503, "TNC is not connected") from exc
    return station.config_state() | {"sent": sent}


# ----------------------------------------------------------------- stations
@router.get("/stations", response_model=list[schemas.StationOut])
async def list_stations(
    s: SessionDep,
    hours: Annotated[float | None, Query(gt=0)] = None,
    call: Annotated[
        str | None, Query(pattern=r"^[A-Za-z0-9]{1,9}$", description="callsign without SSID")
    ] = None,
) -> list[Station]:
    """Stations, objects and items, newest first. With ``hours``, only those heard that
    recently (your own station and objects are always included). With ``call``, only that
    callsign under any SSID, which is how the page checks an addressee has ever been heard."""
    q = select(Station).order_by(Station.last_heard.desc())
    if hours is not None:
        q = q.where(or_(Station.last_heard >= utcnow() - timedelta(hours=hours), Station.local.is_(True)))
    if call is not None:
        base = call.upper()
        q = q.where(Station.kind == "station", or_(Station.name == base, Station.name.like(f"{base}-%")))
    return list((await s.execute(q.limit(5000))).scalars())


# Registered after the other /stations/... routes (see the end of the telemetry route): object
# and item names may contain "/", so these routes take {name:path}, and this one would swallow them.
async def get_station_detail(name: str, s: SessionDep) -> Station:
    st = (await s.execute(select(Station).where(Station.name == name))).scalar_one_or_none()
    if st is None:
        raise HTTPException(404, "station not found")
    return st


@router.get("/tracks")
async def all_tracks(
    s: SessionDep, hours: Annotated[float, Query(gt=0, le=168)] = 1
) -> dict[str, list[list[float | str]]]:
    """Recent position history of everything that moved: ``{name: [[lat, lon, iso time], ...]}``,
    oldest first. Stations and objects with fewer than two points are left out."""
    q = (
        select(Station.name, TrackPoint.lat, TrackPoint.lon, TrackPoint.ts)
        .join(Station, Station.id == TrackPoint.station_id)
        .where(TrackPoint.ts >= utcnow() - timedelta(hours=hours))
        .order_by(TrackPoint.ts.desc())
        .limit(50_000)  # newest kept if a busy week exceeds this
    )
    tracks: dict[str, list[list[float | str]]] = {}
    for name, lat, lon, ts in reversed((await s.execute(q)).tuples().all()):
        tracks.setdefault(name, []).append([lat, lon, ts.isoformat()])
    return {name: pts for name, pts in tracks.items() if len(pts) >= 2}


@router.get("/stations/{name:path}/track", response_model=list[schemas.TrackPointOut])
async def station_track(
    name: str, s: SessionDep, hours: Annotated[float, Query(gt=0)] = 24
) -> list[TrackPoint]:
    st = (await s.execute(select(Station).where(Station.name == name))).scalar_one_or_none()
    if st is None:
        raise HTTPException(404, "station not found")
    q = (
        select(TrackPoint)
        .where(TrackPoint.station_id == st.id, TrackPoint.ts >= utcnow() - timedelta(hours=hours))
        .order_by(TrackPoint.ts)
        .limit(2000)
    )
    return list((await s.execute(q)).scalars())


@router.get("/stations/{name:path}/packets")
async def station_packets(name: str, s: SessionDep, limit: int = 50) -> list[dict[str, object]]:
    """Recent packets for a station, or for an object/item (from whoever sent it)."""
    rows = await _packets_for(s, name, min(limit, 500))
    out = []
    for p in rows:
        d = schemas.PacketOut.model_validate(p).model_dump(mode="json")
        digis = used_digis(p.path) if p.direction == "rx" else []
        d["how"] = (
            "sent by you"
            if p.direction == "tx"
            else (f"via {', '.join(digis)}" if digis else ("digipeated" if "*" in p.path else "direct"))
        )
        out.append(d)
    return out


async def _packets_for(s: AsyncSession, name: str, limit: int) -> list[Packet]:
    """Newest-first packets for a station, or for an object/item (from whoever sent it)."""
    st = (await s.execute(select(Station).where(Station.name == name))).scalar_one_or_none()
    if st is not None and st.kind in ("object", "item"):
        q = select(Packet).where(Packet.source == st.source).order_by(Packet.id.desc()).limit(2000)
        return [
            p
            for p in (await s.execute(q)).scalars()
            if p.ptype in ("object", "item") and aprs.parse(p.source, p.dest, [], p.info).name == name
        ][:limit]
    q = select(Packet).where(Packet.source == name).order_by(Packet.id.desc()).limit(limit)
    return list((await s.execute(q)).scalars())


@router.get("/stations/{name:path}/messages", response_model=list[schemas.MessageOut])
async def station_messages(
    name: str, s: SessionDep, limit: Annotated[int, Query(ge=1, le=500)] = 100
) -> list[Message]:
    """Messages a station sent or was sent, newest first: yours with it, and those overheard
    between it and others. For an object or item, those of whoever sent it. Callsigns are
    compared ignoring case, as the station does. Overheard ones are kept for
    OVERHEARD_RETENTION_DAYS."""
    st = (await s.execute(select(Station).where(Station.name == name))).scalar_one_or_none()
    call = (st.source if st is not None and st.kind in ("object", "item") else name).upper()
    q = (
        select(Message)
        .where(or_(func.upper(Message.source) == call, func.upper(Message.addressee) == call))
        .order_by(Message.id.desc())
        .limit(limit)
    )
    return list((await s.execute(q)).scalars())


def _like_prefix(text: str) -> str:
    """``text`` escaped for a LIKE pattern (with ``escape="\\"``), as a prefix."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


@router.get("/stations/{name:path}/overview")
async def station_overview(name: str, s: SessionDep, station: StationDep) -> dict[str, object]:
    """What else is known about a station: the same callsign's other SSIDs, the objects and
    items it sent, its alerts and bulletins, and its packets in the log by connection. For an
    object or item, all but the alerts are about whoever sent it (``sender``); the alerts are
    always about the station, object or item itself. ``kept_days`` says how far back the app
    keeps each kind of record (0: forever)."""
    st = (await s.execute(select(Station).where(Station.name == name))).scalar_one_or_none()
    if st is None:
        raise HTTPException(404, "station not found")
    sender = st.name if st.kind == "station" else st.source
    base = sender.split("-")[0]
    others = await s.execute(
        select(Station)
        .where(
            Station.kind == "station",
            or_(Station.name == base, Station.name.like(_like_prefix(base + "-"), escape="\\")),
            Station.name != st.name,
        )
        .order_by(Station.last_heard.desc())
        .limit(50)
    )
    objects = await s.execute(
        select(Station)
        .where(Station.source == sender, Station.kind.in_(("object", "item")), Station.name != st.name)
        .order_by(Station.last_heard.desc())
        .limit(200)
    )
    alerts = await s.execute(
        select(Alert).where(Alert.station == st.name).order_by(Alert.id.desc()).limit(20)
    )
    bulletins = await s.execute(
        select(Bulletin).where(Bulletin.source == sender).order_by(Bulletin.last_heard.desc()).limit(50)
    )
    counts = await s.execute(
        select(Packet.direction, Packet.via, func.count(), func.min(Packet.ts), func.max(Packet.ts))
        .where(Packet.source == sender)
        .group_by(Packet.direction, Packet.via)
    )
    by_via: list[dict[str, Any]] = [
        {"direction": d, "via": via or "", "count": n, "first": lo.isoformat(), "last": hi.isoformat()}
        for d, via, n, lo, hi in counts.tuples()
    ]
    unique = await s.scalar(
        select(func.count()).where(
            Packet.source == sender, Packet.direction == "rx", Packet.duplicate.is_(False)
        )
    )

    def out(model: type[schemas.ORM], rows: Any) -> list[dict[str, Any]]:
        return [model.model_validate(r).model_dump(mode="json") for r in rows.scalars()]

    return {
        "sender": sender,
        "other_ssids": out(schemas.StationOut, others),
        "objects": out(schemas.StationOut, objects),
        "alerts": out(schemas.AlertOut, alerts),
        "bulletins": out(schemas.BulletinOut, bulletins),
        "kept_days": {
            "packets": station.settings.packet_retention_days,
            "stations": station.settings.station_retention_days,
            "objects": station.settings.object_retention_days,
            "overheard": station.settings.overheard_retention_days,
        },
        "packets": {
            "received": unique or 0,
            "first": min((r["first"] for r in by_via), default=None),
            "by_via": sorted(by_via, key=lambda r: -int(r["count"])),
        },
    }


@router.get("/stations/{name:path}/route")
async def station_route(name: str, s: SessionDep, station: StationDep) -> dict[str, object] | None:
    """Trace of the station's most recent received packet (for hover on the map).
    Falls back to its latest sent packet (e.g. your own) if none was received."""
    rows = await _packets_for(s, name, 50)
    # Like aprs.fi: follow the latest position report (an object's own packet
    # for objects), then any received packet, then anything we sent.
    positional = [p for p in rows if p.ptype == "position"] or [
        p for p in rows if p.ptype in ("object", "item")
    ]
    row = next(
        (p for p in positional if p.direction == "rx"),
        next((p for p in rows if p.direction == "rx"), rows[0] if rows else None),
    )
    return None if row is None else await _analyze_row(s, row, station)


@router.get("/packets/{packet_id}")
async def packet_detail(packet_id: int, s: SessionDep, station: StationDep) -> dict[str, object]:
    """One packet decoded, with the device that sent it and its route on the map."""
    row = await s.get(Packet, packet_id)
    if row is None:
        raise HTTPException(404, "packet not found")
    return await _analyze_row(s, row, station)


async def _analyze_row(s: AsyncSession, row: Packet, station: AprsStation) -> dict[str, object]:
    parsed = aprs.parse(row.source, row.dest, [], row.info)
    names = {row.source, *(h["call"] for h in path_hops(row.path))}
    if parsed.name:
        names.add(parsed.name)
    res = await s.execute(select(Station).where(Station.name.in_(names)))
    known = {st.name: st for st in res.scalars()}
    me = (station.cfg.mycall, station.cfg.beacon_lat, station.cfg.beacon_lon)
    return schemas.PacketOut.model_validate(row).model_dump(mode="json") | analyze(row, known, me)


# ------------------------------------------------------------------ packets
@router.get("/packets", response_model=list[schemas.PacketOut])
async def list_packets(
    s: SessionDep, limit: int = 200, before: int | None = None, via: str | None = None
) -> list[Packet]:
    limit = min(limit, 1000)
    q = select(Packet).order_by(Packet.id.desc())
    if before is not None:
        q = q.where(Packet.id < before)
    ids = _ids(via)
    if ids is None:
        return list((await s.execute(q.limit(limit))).scalars())
    # "via" can list several ids on sent packets, so match in Python.
    rows = (await s.execute(q.limit(20_000))).scalars()
    return [p for p in rows if set((p.via or "").split(",")) & ids][:limit]


# ------------------------------------------------------------------- alerts
@router.get("/alerts", response_model=list[schemas.AlertOut])
async def list_alerts(s: SessionDep, limit: int = 50) -> list[Alert]:
    q = select(Alert).order_by(Alert.id.desc()).limit(min(limit, 500))
    return list((await s.execute(q)).scalars())


@router.post("/alerts/read", status_code=204)
async def alerts_read(s: SessionDep) -> Response:
    for a in (await s.execute(select(Alert).where(Alert.read.is_(False)))).scalars():
        a.read = True
    await s.commit()
    return Response(status_code=204)


@router.delete("/alerts", status_code=204)
async def alerts_clear(s: SessionDep) -> Response:
    await s.execute(sa_delete(Alert))
    await s.commit()
    return Response(status_code=204)


# ------------------------------------------------------------ who hears me
@router.get("/heard-me")
async def heard_me(
    s: SessionDep, station: StationDep, hours: Annotated[float, Query(gt=0, le=168)] = 24
) -> dict[str, object]:
    """Who relayed this station's packets: digipeaters heard repeating them
    on RF, and iGates that passed them to APRS-IS."""
    cfg = station.cfg
    since = utcnow() - timedelta(hours=hours)
    q = select(Packet).where(Packet.source == cfg.mycall, Packet.ts >= since).order_by(Packet.ts)
    rows = list((await s.execute(q)).scalars())
    sent = [p for p in rows if p.direction == "tx"]
    back = [p for p in rows if p.direction == "rx"]
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    for p in back:
        hops = [h for h in path_hops(p.path) if h["used"] and not h["alias"]]
        for i, h in enumerate(hops):
            role = "igate" if h.get("igate") else "digi"
            a = agg.setdefault(
                (h["call"], role),
                {"call": h["call"], "role": role, "packets": 0, "via": set(), "first_hop": 0},
            )
            a["packets"] += 1
            a["last"] = p.ts.isoformat()
            a["via"].update(v for v in (p.via or "").split(",") if v)
            if i == 0 and role == "digi":
                a["first_hop"] += 1  # it heard us directly
    names = {k[0] for k in agg}
    known = (
        {st.name: st for st in (await s.execute(select(Station).where(Station.name.in_(names)))).scalars()}
        if names
        else {}
    )
    out = []
    for a in agg.values():
        st = known.get(a["call"])
        km = None
        if st is not None and st.lat is not None and st.lon is not None and cfg.beacon_lat is not None:
            assert cfg.beacon_lon is not None
            km = round(haversine_km(cfg.beacon_lat, cfg.beacon_lon, st.lat, st.lon), 1)
        out.append(
            a
            | {
                "via": sorted(a["via"]),
                "km": km,
                "lat": st.lat if st else None,
                "lon": st.lon if st else None,
            }
        )
    out.sort(key=lambda r: (-r["packets"], r["call"]))
    return {
        "hours": hours,
        "sent": len(sent),
        "heard_back": len(back),
        "gated": sum(1 for p in back if any(h.get("igate") for h in path_hops(p.path))),
        "relays": out,
        "me": {"call": cfg.mycall, "lat": cfg.beacon_lat, "lon": cfg.beacon_lon},
    }


# ------------------------------------------------------- weather & telemetry
@router.get("/weather")
async def weather_overview(
    s: SessionDep, station: StationDep, hours: Annotated[float, Query(gt=0, le=168)] = 24
) -> dict[str, object]:
    """All weather stations heard recently, plus weather alert messages (NWS etc.)."""
    cfg = station.cfg
    since = utcnow() - timedelta(hours=hours)
    q = select(Station).where(Station.weather.is_not(None), Station.last_heard >= since)
    stations = []
    for st in (await s.execute(q)).scalars():
        if not st.weather:
            continue
        km = None
        if (
            st.lat is not None
            and st.lon is not None
            and cfg.beacon_lat is not None
            and cfg.beacon_lon is not None
        ):
            km = round(haversine_km(cfg.beacon_lat, cfg.beacon_lon, st.lat, st.lon), 1)
        stations.append({
            "name": st.name, "lat": st.lat, "lon": st.lon, "km": km, "weather": st.weather,
            "last_heard": st.last_heard.isoformat(), "heard_on": st.heard_on, "comment": st.comment,
        })  # fmt: skip
    stations.sort(key=lambda r: (r["km"] is None, r["km"] or 0))
    # NWS products arrive as messages addressed to NWS-xxxxx / NWS_xxx, or sent by such calls.
    mq = (
        select(Message)
        .where(
            Message.ts >= since,
            Message.direction != "out",
            or_(
                *(Message.addressee.like(p) for p in WX_ALERT_PATTERNS),
                *(Message.source.like(p) for p in WX_ALERT_PATTERNS),
            ),
        )
        .order_by(Message.ts.desc())
        .limit(100)
    )
    alerts = [
        {"ts": m.ts.isoformat(), "source": m.source, "addressee": m.addressee, "text": m.text, "via": m.via}
        for m in (await s.execute(mq)).scalars()
    ]
    return {"stations": stations, "alerts": alerts}


@router.get("/stations/{name:path}/weather")
async def station_weather(
    name: str, s: SessionDep, hours: Annotated[float, Query(gt=0, le=168)] = 24
) -> dict[str, object]:
    st = (await s.execute(select(Station).where(Station.name == name))).scalar_one_or_none()
    if st is None:
        raise HTTPException(404, "station not found")
    q = (
        select(WeatherReport)
        .where(WeatherReport.station_id == st.id, WeatherReport.ts >= utcnow() - timedelta(hours=hours))
        .order_by(WeatherReport.ts)
        .limit(5000)
    )
    series = [{"ts": r.ts.isoformat(), **r.data} for r in (await s.execute(q)).scalars()]
    return {"latest": st.weather, "series": series}


@router.get("/stations/{name:path}/telemetry")
async def station_telemetry(
    name: str, s: SessionDep, hours: Annotated[float, Query(gt=0, le=168)] = 24
) -> dict[str, object]:
    """Telemetry with the station's own labels, units and scaling applied."""
    st = (await s.execute(select(Station).where(Station.name == name))).scalar_one_or_none()
    if st is None:
        raise HTTPException(404, "station not found")
    d = await s.get(TelemetryDef, name)
    parm = (d.parm if d and d.parm else []) + [""] * 13
    unit = (d.unit if d and d.unit else []) + [""] * 13
    eqns = (d.eqns if d and d.eqns else []) + [0.0] * 15
    have_eqns = bool(d and d.eqns)

    def scale(i: int, v: float) -> float:
        if not have_eqns:
            return v
        a, b, c = eqns[i * 3 : i * 3 + 3]
        return round(a * v * v + b * v + c, 3)

    q = (
        select(TelemetryReport)
        .where(TelemetryReport.station_id == st.id, TelemetryReport.ts >= utcnow() - timedelta(hours=hours))
        .order_by(TelemetryReport.ts)
        .limit(5000)
    )
    rows = list((await s.execute(q)).scalars())
    series = [
        {
            "ts": r.ts.isoformat(),
            "seq": r.seq,
            "values": [scale(i, v) for i, v in enumerate(r.analog[:5])],
            "bits": r.bits,
        }
        for r in rows
    ]
    last = rows[-1] if rows else None
    sense = d.bits if d and d.bits else "11111111"
    return {
        "title": d.title if d else None,
        "defined": d is not None,
        "channels": [
            {
                "name": parm[i] or f"A{i + 1}",
                "unit": unit[i],
                "value": scale(i, last.analog[i]) if last and i < len(last.analog) else None,
                "raw": last.analog[i] if last and i < len(last.analog) else None,
            }
            for i in range(5)
        ],
        "bits": [
            {
                "name": parm[5 + i] or f"B{i + 1}",
                "label": unit[5 + i],
                # A bit is "active" when it matches the station's BITS sense.
                "on": bool(
                    last and i < len(last.bits) and last.bits[i] == (sense[i] if i < len(sense) else "1")
                ),
            }
            for i in range(8)
        ],
        "series": series,
    }


router.add_api_route(
    "/stations/{name:path}", get_station_detail, methods=["GET"], response_model=schemas.StationOut
)


# ----------------------------------------------------------------- messages
@router.get("/messages", response_model=list[schemas.MessageOut])
async def list_messages(s: SessionDep, include_overheard: bool = False, limit: int = 1000) -> list[Message]:
    q = select(Message).order_by(Message.ts.desc()).limit(min(limit, 5000))
    if not include_overheard:
        q = q.where(Message.direction != "ovh")
    return list(reversed((await s.execute(q)).scalars().all()))


@router.post("/messages", response_model=list[schemas.MessageOut], status_code=201)
async def send_message(body: schemas.MessageIn, station: StationDep) -> list[Message]:
    try:
        return await station.send_message(body.to, body.text, body.path, body.tx_on or None)
    except (TxDisabled, AprsError) as exc:
        raise _tx_error(exc) from exc


@router.post("/messages/{message_id}/cancel", response_model=schemas.MessageOut)
async def cancel_message(message_id: int, station: StationDep) -> Message:
    msg = await station.cancel_message(message_id)
    if msg is None:
        raise HTTPException(404, "outgoing message not found")
    return msg


@router.post("/messages/read", status_code=204)
async def mark_read(body: schemas.MarkReadIn, station: StationDep) -> Response:
    await station.mark_read(body.peer)
    return Response(status_code=204)


@router.get("/messages/unread")
async def unread_count(s: SessionDep) -> dict[str, int]:
    q = select(func.count()).select_from(Message).where(Message.direction == "in", Message.read.is_(False))
    return {"unread": int((await s.execute(q)).scalar_one())}


# ------------------------------------------------------------------ plugins
@router.get("/plugins")
async def list_plugins(plugins: PluginsDep) -> dict[str, Any]:
    """The plugins found, which are running, and what each one reports about itself."""
    return plugins.state()


# ---------------------------------------------------------------- bulletins
@router.get("/bulletins", response_model=list[schemas.BulletinOut])
async def list_bulletins(s: SessionDep, hours: Annotated[float | None, Query(gt=0)] = None) -> list[Bulletin]:
    q = select(Bulletin).order_by(Bulletin.bln_id, Bulletin.last_heard.desc())
    if hours is not None:
        q = q.where((Bulletin.local.is_(True)) | (Bulletin.last_heard >= utcnow() - timedelta(hours=hours)))
    return list((await s.execute(q)).scalars())


@router.post("/bulletins", response_model=schemas.BulletinOut, status_code=201)
async def post_bulletin(body: schemas.BulletinIn, station: StationDep) -> Bulletin:
    try:
        return await station.post_bulletin(
            body.bln_id, body.group, body.text, body.interval_s, body.count, body.path, body.tx_on or None
        )
    except (TxDisabled, AprsError) as exc:
        raise _tx_error(exc) from exc


@router.post("/bulletins/{bulletin_id}/stop", response_model=schemas.BulletinOut)
async def stop_bulletin(bulletin_id: int, station: StationDep) -> Bulletin:
    b = await station.stop_bulletin(bulletin_id, remove=False)
    if b is None:
        raise HTTPException(404, "bulletin not found")
    return b


@router.delete("/bulletins/{bulletin_id}", status_code=204)
async def delete_bulletin(bulletin_id: int, station: StationDep) -> Response:
    if await station.stop_bulletin(bulletin_id, remove=True) is None:
        raise HTTPException(404, "bulletin not found")
    return Response(status_code=204)


# ------------------------------------------------------------------ objects
@router.get("/objects", response_model=list[schemas.LocalObjectOut])
async def list_objects(s: SessionDep) -> list[LocalObject]:
    return list((await s.execute(select(LocalObject).order_by(LocalObject.name))).scalars())


@router.post("/objects", response_model=schemas.LocalObjectOut, status_code=201)
async def upsert_object(body: schemas.ObjectIn, station: StationDep) -> LocalObject:
    try:
        return await station.upsert_object(body)
    except (TxDisabled, AprsError) as exc:
        raise _tx_error(exc) from exc


@router.post("/objects/{object_id}/kill", response_model=schemas.LocalObjectOut)
async def kill_object(object_id: int, station: StationDep) -> LocalObject:
    try:
        obj = await station.kill_object(object_id)
    except TxDisabled as exc:
        raise _tx_error(exc) from exc
    if obj is None:
        raise HTTPException(404, "object not found")
    return obj


@router.delete("/objects/{object_id}", status_code=204)
async def delete_object(object_id: int, station: StationDep) -> Response:
    if not await station.delete_object(object_id):
        raise HTTPException(404, "object not found")
    return Response(status_code=204)


# -------------------------------------------------------------------- tiles
@router.get("/tiles/layers")
async def tile_layers(tiles: TilesDep) -> list[dict[str, object]]:
    return await tiles.layers()


@router.post("/tiles/estimate")
async def tile_estimate(body: schemas.TileAreaIn, tiles: TilesDep) -> dict[str, object]:
    try:
        return tiles.estimate(body.provider, _bbox(body), body.zmin, body.zmax)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/tiles/download", status_code=202)
async def tile_download(body: schemas.TileAreaIn, tiles: TilesDep) -> dict[str, object]:
    try:
        job = await tiles.start_job(body.provider, _bbox(body), body.zmin, body.zmax)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return job.as_dict()


@router.get("/tiles/download")
async def tile_job(tiles: TilesDep) -> dict[str, object] | None:
    return tiles.job.as_dict() if tiles.job else None


@router.post("/tiles/download/cancel")
async def tile_cancel(tiles: TilesDep) -> dict[str, object] | None:
    job = await tiles.cancel_job()
    return job.as_dict() if job else None


@router.post("/tiles/viewed")
async def tile_viewed(body: schemas.TileViewIn, tiles: TilesDep) -> dict[str, object]:
    """The map reports what you're looking at so it can be saved for offline use."""
    try:
        return tiles.request_prefetch(body.layer, _bbox(body), body.zoom)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/tiles/coverage")
async def tile_coverage(
    tiles: TilesDep,
    layer: str,
    z: Annotated[int, Query(ge=0, le=20)],
    west: Annotated[float, Query(ge=-180, le=180)],
    south: Annotated[float, Query(ge=-90, le=90)],
    east: Annotated[float, Query(ge=-180, le=180)],
    north: Annotated[float, Query(ge=-90, le=90)],
) -> dict[str, object]:
    """Which tiles at zoom ``z`` in this area are saved (for the coverage overlay)."""
    try:
        bbox = BBox(west, south, east, north)
        bbox.validate()
        return await tiles.coverage(layer, z, bbox)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.delete("/tiles/layers/{layer}/areas/{area_id}", status_code=204)
async def tile_forget_area(layer: str, area_id: int, tiles: TilesDep) -> Response:
    """Remove an area from the list (its tiles stay saved)."""
    try:
        await tiles.forget_area(layer, area_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return Response(status_code=204)


@router.delete("/tiles/layers/{layer}", status_code=204)
async def tile_delete_layer(layer: str, tiles: TilesDep) -> Response:
    try:
        await tiles.delete_layer(layer)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return Response(status_code=204)


def _bbox(body: schemas.TileAreaIn | schemas.TileViewIn) -> BBox:
    return BBox(body.west, body.south, body.east, body.north)


@tiles_router.get("/tiles/{layer}/{z}/{x}/{y}")
async def tile(layer: str, z: int, x: int, y: int, tiles: TilesDep) -> Response:
    result = await tiles.get_tile(layer, z, x, y)
    if result is None:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    data, mime = result
    return Response(content=data, media_type=mime, headers={"Cache-Control": "max-age=86400"})


# ---------------------------------------------------------------- websocket
@ws_router.websocket("/ws")
async def events(ws: WebSocket) -> None:
    station: AprsStation = ws.app.state.station
    await ws.accept()
    station.hub.add(ws)
    try:
        await ws.send_json({"type": "status", "data": station.status()})
        while True:
            await ws.receive_text()  # keepalive pings from the browser
    except WebSocketDisconnect:
        pass
    finally:
        station.hub.remove(ws)
