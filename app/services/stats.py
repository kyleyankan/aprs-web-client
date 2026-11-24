"""Station health and channel statistics for the Stats page."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from app.models import Packet
from app.services import aprs
from app.services.packet_info import haversine_km, path_hops, used_digis

BIT_STUFFING = 1.05  # average overhead of HDLC bit stuffing
TAIL_S = 0.03  # trailing flags / TX tail


def frame_bytes(p: Packet) -> int:
    """AX.25 UI frame size: addresses + control/PID + info + FCS."""
    n_digis = len([h for h in p.path.split(",") if h])
    return 7 * (2 + n_digis) + 2 + len(p.info.encode("utf-8", "replace")) + 2


def airtime_s(p: Packet, baud: int, txdelay_s: float) -> float:
    return txdelay_s + frame_bytes(p) * 8 * BIT_STUFFING / baud + TAIL_S


def compute(
    rows: list[Packet],
    now: datetime,
    hours: float,
    *,
    baud: int,
    txdelay_ms: int,
    me: tuple[float | None, float | None],
) -> dict[str, Any]:
    txdelay_s = txdelay_ms / 1000
    window_s = hours * 3600
    rx = [p for p in rows if p.direction == "rx"]
    tx = [p for p in rows if p.direction == "tx"]

    air_rx = sum(airtime_s(p, baud, txdelay_s) for p in rx)
    air_tx = sum(airtime_s(p, baud, txdelay_s) for p in tx)

    # Time series: hourly over the window, per-minute over the last hour.
    n_hours = max(1, int(round(hours)))
    hourly: list[dict[str, float]] = [{"rx": 0, "tx": 0, "air_s": 0.0} for _ in range(n_hours)]
    minutes: list[dict[str, float]] = [{"rx": 0, "tx": 0, "air_s": 0.0} for _ in range(60)]
    busiest_10m: dict[int, float] = {}
    for p in rows:
        age = (now - p.ts).total_seconds()
        a = airtime_s(p, baud, txdelay_s)
        slot = int(p.ts.timestamp() // 600)
        busiest_10m[slot] = busiest_10m.get(slot, 0.0) + a
        h = n_hours - 1 - int(age // 3600)
        if 0 <= h < n_hours:
            hourly[h][p.direction] += 1
            hourly[h]["air_s"] += a
        m = 59 - int(age // 60)
        if 0 <= m < 60:
            minutes[m][p.direction] += 1
            minutes[m]["air_s"] += a
    for b in hourly:
        b["util_pct"] = round(100 * b["air_s"] / 3600, 2)
        b["air_s"] = round(b["air_s"], 1)
    for b in minutes:
        b["util_pct"] = round(100 * b["air_s"] / 60, 1)
        b["air_s"] = round(b["air_s"], 2)
    peak = max(busiest_10m.values(), default=0.0)

    # Who, how and what.
    sources: Counter[str] = Counter(p.source for p in rx)
    digis: Counter[str] = Counter()
    direct = digipeated = 0
    types: Counter[str] = Counter(p.ptype for p in rx)
    errors = sum(1 for p in rx if p.error)
    last_hop_heard: Counter[str] = Counter()  # who we actually hear on RF
    ranges: dict[str, dict[str, Any]] = {}
    mylat, mylon = me
    for p in rx:
        used = [h for h in path_hops(p.path) if h["used"]]
        named = used_digis(p.path)
        digis.update(named)
        if used:
            digipeated += 1
            if named and not used[-1]["alias"]:
                last_hop_heard[named[-1]] += 1
        else:
            direct += 1
            last_hop_heard[p.source] += 1
            if mylat is not None and mylon is not None and p.ptype in ("position", "object", "item"):
                pos = aprs.parse(p.source, p.dest, [], p.info).position
                if pos is not None:
                    km = haversine_km(mylat, mylon, pos.lat, pos.lon)
                    if km > ranges.get(p.source, {}).get("km", -1):
                        ranges[p.source] = {"call": p.source, "km": round(km, 1)}

    last_rx = max((p.ts for p in rx), default=None)
    last_tx = max((p.ts for p in tx), default=None)
    return {
        "window_hours": hours,
        "assumptions": {"baud": baud, "txdelay_ms": txdelay_ms},
        "packets": {"rx": len(rx), "tx": len(tx), "decode_errors": errors},
        "rates": {
            "rx_per_hour": round(len(rx) / hours, 1),
            "tx_per_hour": round(len(tx) / hours, 1),
            "rx_last_10m": sum(1 for p in rx if (now - p.ts) <= timedelta(minutes=10)),
        },
        "airtime": {
            "rx_s": round(air_rx, 1),
            "tx_s": round(air_tx, 1),
            "util_pct": round(100 * (air_rx + air_tx) / window_s, 2),
            "tx_util_pct": round(100 * air_tx / window_s, 3),
            "tx_share_pct": round(100 * air_tx / (air_rx + air_tx), 1) if air_rx + air_tx else 0.0,
            "peak_10m_pct": round(100 * peak / 600, 1),
        },
        "stations_heard": len(sources),
        "direct_pct": round(100 * direct / len(rx), 1) if rx else None,
        "digipeated_pct": round(100 * digipeated / len(rx), 1) if rx else None,
        "top_stations": [{"call": c, "packets": n} for c, n in sources.most_common(10)],
        "top_digis": [{"call": c, "packets": n} for c, n in digis.most_common(10)],
        "heard_on_rf": [{"call": c, "packets": n} for c, n in last_hop_heard.most_common(10)],
        "types": dict(types.most_common()),
        "longest_direct": sorted(ranges.values(), key=lambda r: -r["km"])[:5],
        "last_rx": last_rx.isoformat() if last_rx else None,
        "last_tx": last_tx.isoformat() if last_tx else None,
        "hourly": hourly,
        "minutes": minutes,
    }
