"""Explain a stored packet the way aprs.fi does: decoded fields, the device
that sent it, and the route it took (station -> digipeaters -> you)."""

from __future__ import annotations

import math
import re
from dataclasses import asdict
from typing import Any

from app.models import Packet, Station
from app.services import aprs, devices

# Generic path aliases (no location), q-constructs and internet markers.
_ALIAS_RE = re.compile(
    r"^(WIDE\d?|TRACE\d?|RELAY|TEMP\d?|ECHO|GATE|NCA|SGATE|RFONLY|NOGATE|NOHOP|TCPIP|TCPXX|Q[A-Z]{2})(-\d{1,2})?$",
    re.IGNORECASE,
)


_Q_RE = re.compile(r"^q[A-Z]{2}$", re.IGNORECASE)


def is_alias(call: str) -> bool:
    return bool(_ALIAS_RE.match(call))


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def path_hops(path: str) -> list[dict[str, Any]]:
    """Split a stored path; everything up to the last ``*`` was used."""
    parts = [p for p in path.split(",") if p]
    last_used = max((i for i, p in enumerate(parts) if p.endswith("*")), default=-1)
    # From APRS-IS: a q-construct (qAR, qAO, ...) is followed by the iGate or
    # server that put the packet on the internet. Everything up to it was used.
    q_at = next((i for i, p in enumerate(parts) if _Q_RE.match(p)), -1)
    if q_at >= 0:
        last_used = len(parts) - 1
    hops = []
    for i, p in enumerate(parts):
        call = p.rstrip("*")
        hop: dict[str, Any] = {"call": call, "used": i <= last_used, "alias": is_alias(call)}
        if q_at >= 0 and i == q_at + 1:
            hop |= {"alias": False, "igate": True}
        elif (
            q_at >= 0
            and i < q_at
            and not p.endswith("*")
            and i > max((j for j, x in enumerate(parts[:q_at]) if x.endswith("*")), default=-1)
        ):
            hop["used"] = False  # unused part of the RF path, as the iGate heard it
        hops.append(hop)
    return hops


def used_digis(path: str) -> list[str]:
    """Callsigns of digipeaters that actually relayed a received packet."""
    return [h["call"] for h in path_hops(path) if h["used"] and not h["alias"] and not h.get("igate")]


def _decoded(pkt: aprs.AprsPacket) -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": pkt.type,
        "comment": pkt.comment or None,
        "messaging": pkt.messaging,
        "third_party": pkt.third_party,
        "error": pkt.error,
    }
    if pkt.position:
        out["position"] = asdict(pkt.position)
    if pkt.area:
        out["area"] = pkt.area
    if pkt.weather:
        out["weather"] = pkt.weather
    if pkt.telemetry:
        out["telemetry"] = pkt.telemetry
    if pkt.name is not None:
        out |= {"name": pkt.name, "alive": pkt.alive}
    if pkt.type in ("message", "ack", "rej", "bulletin", "telemetry-def", "query"):
        out |= {"addressee": pkt.addressee, "text": pkt.text, "msgno": pkt.msgno, "reply_ack": pkt.reply_ack}
    if pkt.type == "bulletin":
        out |= {"bulletin_id": pkt.bulletin_id, "bulletin_group": pkt.bulletin_group}
    if pkt.status is not None:
        out["status"] = pkt.status
    if pkt.third_party:
        out |= {"inner_source": pkt.source, "inner_dest": pkt.dest, "inner_path": ",".join(pkt.path)}
    return {k: v for k, v in out.items() if v is not None}


def analyze(
    row: Packet,
    stations: dict[str, Station],
    me: tuple[str, float | None, float | None],
) -> dict[str, Any]:
    """``stations`` maps names to known stations (source, digis, object name);
    ``me`` is (callsign, lat, lon) of this station, used as the receiver."""
    parsed = aprs.parse(row.source, row.dest, [p for p in row.path.split(",") if p], row.info)
    hops = path_hops(row.path)
    if row.direction == "tx":
        for h in hops:
            h["used"] = False  # what we asked for, not what happened
    for h in hops:
        st = None if h["alias"] else stations.get(h["call"])
        if st is not None and st.lat is not None and st.lon is not None:
            h |= {"lat": st.lat, "lon": st.lon, "device": st.device}

    # Where the packet came from: its own position, else the sender's last known.
    name = parsed.name if parsed.name else row.source
    origin = stations.get(name) or stations.get(row.source)
    if parsed.position:
        src = {"lat": parsed.position.lat, "lon": parsed.position.lon, "known_from": "this packet"}
    elif origin is not None and origin.lat is not None and origin.lon is not None:
        src = {"lat": origin.lat, "lon": origin.lon, "known_from": "last known position"}
    else:
        src = {}

    points: list[dict[str, Any]] = []
    if src:
        points.append({"call": name, "role": "source", **src})
    igate = next((h for h in hops if h.get("igate")), None)
    from_internet = any(_Q_RE.match(h["call"]) for h in hops)
    for h in hops:
        if h["used"] and "lat" in h:
            role = "igate" if h.get("igate") else "digi"
            points.append({"call": h["call"], "role": role, "lat": h["lat"], "lon": h["lon"]})
    mycall, mylat, mylon = me
    # A packet that came over the internet has no radio hop to us to draw.
    if row.direction == "rx" and not from_internet and mylat is not None and mylon is not None:
        points.append({"call": mycall, "role": "you", "lat": mylat, "lon": mylon})
    total = 0.0
    for a, b in zip(points, points[1:], strict=False):
        b["km_from_prev"] = round(haversine_km(a["lat"], a["lon"], b["lat"], b["lon"]), 1)
        total += b["km_from_prev"]

    used = [h for h in hops if h["used"]]
    unknown = [h["call"] for h in used if not h["alias"] and "lat" not in h]
    if row.direction == "tx":
        how = "sent by you"
    elif from_internet:
        rf = [h["call"] for h in used if not h["alias"] and not h.get("igate")]
        how = (
            "via internet"
            + (f", gated by {igate['call']}" if igate else "")
            + (f" (RF via {', '.join(rf)})" if rf else "")
        )
    elif not used:
        how = "heard direct"
    else:
        named = [h["call"] for h in used if not h["alias"]]
        how = f"via {', '.join(named)}" if named else "digipeated (digipeater did not add its callsign)"
    return {
        "decoded": _decoded(parsed),
        "device": devices.identify(row.dest, parsed.extra),
        "raw": f"{row.source}>{row.dest}{',' + row.path if row.path else ''}:{row.info}",
        "hops": hops,
        "how": how,
        "route": points,
        "route_km": round(total, 1) if len(points) > 1 else None,
        "unlocated_digis": unknown,
        "receiver_known": mylat is not None,
    }
