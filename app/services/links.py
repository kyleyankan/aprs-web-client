"""Which stations have shown they can reach each other by radio, worked out from packet paths.

A packet's path records who relayed it.  ``A>APRS,D1*,D2*`` heard by us on a radio means three
radio hops happened: A to D1, D1 to D2, and D2 to us.  From APRS-IS, ``A>APRS,D1*,qAR,IG`` means
A to D1 and D1 to the iGate IG.  Each such hop is evidence of a working link in that direction.

What this cannot see: a hop made through a digipeater that left only its alias in the path
(``WIDE1*``) has no callsign to attach to, so the chain is broken there; and nothing here measures
signal strength.  "Health" is how often and how recently a link carried a packet.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from app.services.packet_info import haversine_km, is_alias

_Q_RE = re.compile(r"^q[A-Za-z]{2}$")
# q-constructs that mean "an iGate heard this on the radio" (the others came in over the internet).
RF_GATED = {"qAR", "qAr", "qAO", "qAo"}


def hops(source: str, path: str, receiver: str | None) -> list[tuple[str, str]]:
    """The radio hops one packet shows, as (sender, receiver) pairs.

    ``receiver`` is who heard the last hop when the packet came straight off a radio (us);
    for a packet from APRS-IS the iGate named after the q-construct is used instead."""
    parts = [p for p in path.split(",") if p]
    q_at = next((i for i, p in enumerate(parts) if _Q_RE.match(p)), -1)
    if q_at >= 0:
        if parts[q_at] not in RF_GATED or q_at + 1 >= len(parts):
            return []
        receiver = parts[q_at + 1].rstrip("*").upper()
        parts = parts[:q_at]
    if any(p.rstrip("*").upper().startswith("TCP") for p in parts):
        return []  # entered over the internet; whatever is in the path is not a radio hop
    last_used = max((i for i, p in enumerate(parts) if p.endswith("*")), default=-1)
    # Everything up to the last starred entry relayed the packet.  An alias there is a
    # digipeater that did not give its callsign: an unknown station, which breaks the chain.
    chain: list[str | None] = [source.upper()]
    for p in parts[: last_used + 1]:
        call = p.rstrip("*").upper()
        chain.append(None if is_alias(call) else call)
    chain.append(receiver.upper() if receiver else None)
    return [(a, b) for a, b in zip(chain, chain[1:], strict=False) if a and b and a != b]


def health(count: int, age_s: float, window_s: float) -> str:
    """strong: carried several packets and one recently; fair: more than one; weak: the rest."""
    if count >= 6 and age_s <= max(1800.0, window_s / 8):
        return "strong"
    if count >= 2 and age_s <= window_s / 2:
        return "fair"
    return "weak"


def compute(
    rows: Iterable[tuple[str, str, datetime, str | None, str]],
    *,
    now: datetime,
    hours: float,
    mycall: str,
    radio_ids: set[str],
    positions: dict[str, tuple[float, float]],
) -> dict[str, Any]:
    """``rows``: (source, path, time, connection ids, first character of the packet) for received
    packets.  ``radio_ids``: the connections that are radios, so we are the last receiver.
    ``positions``: where each known station is."""
    links: dict[tuple[str, str], dict[str, Any]] = {}
    for source, path, ts, via, first in rows:
        if first == "}":
            continue  # a third-party packet carries someone else's packet and path
        on_radio = bool(radio_ids & {v for v in (via or "").split(",") if v})
        for sender, receiver in hops(source, path or "", mycall if on_radio else None):
            a, b = sorted((sender, receiver))
            link = links.setdefault(
                (a, b), {"a": a, "b": b, "a_to_b": 0, "b_to_a": 0, "last": ts, "first": ts}
            )
            link["a_to_b" if sender == a else "b_to_a"] += 1
            link["last"], link["first"] = max(link["last"], ts), min(link["first"], ts)
    out, unplaced = [], 0
    window_s = hours * 3600
    for link in links.values():
        count = link["a_to_b"] + link["b_to_a"]
        pa, pb = positions.get(link["a"]), positions.get(link["b"])
        item: dict[str, Any] = {
            "a": link["a"],
            "b": link["b"],
            "a_to_b": link["a_to_b"],
            "b_to_a": link["b_to_a"],
            "packets": count,
            "both_ways": bool(link["a_to_b"] and link["b_to_a"]),
            "first_heard": link["first"].isoformat(),
            "last_heard": link["last"].isoformat(),
            "health": health(count, (now - link["last"]).total_seconds(), window_s),
            "mine": mycall.upper() in (link["a"], link["b"]),
        }
        if pa and pb:
            item |= {"a_lat": pa[0], "a_lon": pa[1], "b_lat": pb[0], "b_lon": pb[1]}
            item["km"] = round(haversine_km(pa[0], pa[1], pb[0], pb[1]), 1)
        else:
            unplaced += 1
        out.append(item)
    out.sort(key=lambda i: (-i["packets"], i["a"], i["b"]))
    order = {"strong": 0, "fair": 1, "weak": 2}
    return {
        "window_hours": hours,
        "generated": now.isoformat(),
        "count": len(out),
        "unplaced": unplaced,
        "by_health": {h: sum(1 for i in out if i["health"] == h) for h in order},
        "links": out,
    }
