"""Unusual packets: an alert when a station sends something out of the ordinary.

What counts as out of the ordinary (each check can be left out with UNUSUAL_SKIP):

    broken   a station keeps sending packets that cannot be read
    type     a kind of packet that is rarely sent: raw GPS or weather-station data, a query to
             every station, experimental data, or text with no packet type at all
    path     a path that asks for far too many hops, is invalid or is obsolete, or a packet
             that was repeated many times before it got here
    jump     a station that moved impossibly fast between two reports
    far      a station heard directly by a radio from farther than any in the last days
    flying   a station high up or moving fast: a balloon or an aircraft
    busy     a station sending a great many packets in a few minutes

It is news only the first time: a station that does the same odd thing every half hour is
announced once, and again only after it has stopped for UNUSUAL_DAYS.  At start the plugin reads
the packet log of those days to learn what is already normal for your station, so switching it
on (or restarting the app) does not set off a burst of alerts.  When the alerts of the last hour
were raised is remembered across a restart, so UNUSUAL_MAX_PER_HOUR holds then too.

Settings (environment variables):

    UNUSUAL_APRSIS        "true" to look at packets from APRS-IS as well (default: radios only)
    UNUSUAL_DAYS          how long an oddity from a station is remembered (default: 7)
    UNUSUAL_SKIP          checks to leave out, separated by commas (names above)
    UNUSUAL_ALTITUDE_FT   "flying" from this altitude (default: 10000)
    UNUSUAL_SPEED_MPH     "flying" from this speed (default: 150)
    UNUSUAL_BURST         "busy" from this many packets in ten minutes (default: 20)
    UNUSUAL_MAX_PER_HOUR  never more alerts than this in an hour (default: 6)
    UNUSUAL_UNITS         "km" for distances in km (default: miles)
"""

from __future__ import annotations

import asyncio
import re
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cached_property
from typing import Any, ClassVar

from app.plugins import (
    KM_PER_MILE,
    ParsedPacket,
    PathInfo,
    Plugin,
    PluginError,
    Position,
    distance_km,
    format_distance,
    format_span,
    parse_packet,
    parse_time,
    read_path,
)

CHECKS = ("broken", "type", "path", "jump", "far", "flying", "busy")
KNOT_MPH = 1.150779

_CALL = re.compile(r"^[A-Z0-9]{1,9}(-[A-Z0-9]{1,2})?$")
_WIDE = re.compile(r"^(WIDE|TRACE)(\d)(?:-(\d{1,2}))?$")
_OBSOLETE = {"RELAY", "WIDE", "TRACE", "ECHO", "GATE"}
_Q = re.compile(r"^q[A-Z]{2}$", re.IGNORECASE)

BROKEN_TIMES = 3  # unreadable packets from one station ...
BROKEN_WITHIN = timedelta(hours=24)  # ... in this long, before it is worth a word
TEXT_TIMES = 2  # the same for text with no packet type: once may be the tail of a damaged packet
BURST_WITHIN = timedelta(minutes=10)
MANY_DIGIS = 5  # repeated this many times before it got here
JUMP_WITHIN = timedelta(minutes=30)
JUMP_KM, JUMP_KMH = 80.0, 1000.0
FAR_MIN_KM, FAR_BY = 80.0, 1.1  # a new record counts from here, and when it beats the old by this
MAX_MPH = 700.0  # faster than an airliner: a damaged packet, not a station
FORGET_FIX = timedelta(hours=6)
HOUR = timedelta(hours=1)  # the stretch UNUSUAL_MAX_PER_HOUR counts alerts in
CLOCK_SLACK = timedelta(minutes=1)  # a stored alert time may be this far ahead of the clock
KEEP_TIMES = 1000  # the most alert times that are stored

# Rarely sent kinds of packet, by their first character.  "<" (what a station can do) is routine
# for iGates and is not here.
_TYPES = {
    "$": "raw GPS or weather-station data",
    "?": "a query asking every station to answer",
    "{": "experimental (user-defined) data",
    "[": "a grid-square report",
    ",": "test data",
    "%": "direction-finding data",
    "#": "raw weather-station data",
    "*": "raw weather-station data",
}


@dataclass(frozen=True)
class Heard:
    """One packet as the checks see it."""

    ts: datetime
    src: str
    path: str
    info: str
    pkt: ParsedPacket
    radio: bool

    @cached_property
    def route(self) -> PathInfo:
        """How this copy got here.  Worked out once, and only when a check asks."""
        return read_path(self.src, self.path)


@dataclass(frozen=True)
class Finding:
    check: str  # which of CHECKS
    key: str  # what exactly, for remembering it: "type:$", "path:long"
    who: str
    text: str  # the rest of the sentence after the callsign


def _shown(info: str, limit: int = 40) -> str:
    """A packet's text made safe to put in a sentence."""
    text = "".join(c if c.isprintable() else "·" for c in info.strip())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _garbled(info: str) -> bool:
    """Damaged on the air: a good part of it, or its very first character, is not plain text."""
    text = info.strip()
    odd = sum(1 for c in text if not c.isprintable() or ord(c) > 126)
    return odd * 5 >= max(len(text), 1) or (bool(text) and (ord(text[0]) > 126 or not text[0].isprintable()))


class Detector:
    """Looks at packets one at a time, in the order they were heard, and says what is odd
    about each.  It knows nothing of the app: the plugin feeds it and raises the alerts."""

    def __init__(
        self,
        *,
        mycall: str = "",
        home: tuple[float, float] | None = None,
        days: float = 7,
        skip: frozenset[str] = frozenset(),
        altitude_ft: float = 10000,
        speed_mph: float = 150,
        burst: int = 20,
        units: str = "mi",
    ) -> None:
        self.mycall = mycall.upper()
        self.home = home
        self.keep = timedelta(days=days)
        self.on = [c for c in CHECKS if c not in skip]
        self.altitude_ft, self.speed_mph, self.burst, self.units = altitude_ft, speed_mph, burst, units
        self.seen: dict[tuple[str, str], datetime] = {}
        self.unreadable: dict[str, deque[datetime]] = {}
        self.plain: dict[str, deque[datetime]] = {}
        self.recent: dict[str, deque[datetime]] = {}
        self.fix: dict[str, tuple[float, float, datetime]] = {}
        self.far_by_day: dict[int, dict[str, float]] = {}  # day -> station heard directly -> km
        self.packets = 0

    # ------------------------------------------------------------ one packet
    def inspect(
        self, ts: datetime, source: str, dest: str, path: str, info: str, *, radio: bool = True
    ) -> list[Finding]:
        """Everything odd about one packet.  ``radio``: a radio of ours heard it (the other
        way in is APRS-IS)."""
        src = source.upper()
        if not _CALL.match(src) or src == self.mycall:
            return []  # a callsign damaged on the air says nothing about anyone
        self.packets += 1
        h = Heard(ts, src, path, info, parse_packet(source, dest, path, info), radio)
        found: list[Finding] = []
        for check in self.on:
            found += getattr(self, f"_{check}")(h)
        return found

    def news(self, found: list[Finding], ts: datetime) -> list[Finding]:
        """The findings this station has not given cause for lately; all are remembered."""
        fresh = []
        for f in found:
            last = self.seen.get((f.who, f.key))
            if last is None or ts - last > self.keep:
                fresh.append(f)
            self.seen[(f.who, f.key)] = ts
        return fresh

    def farthest(self, now: datetime, but: str = "") -> tuple[float, str]:
        """The farthest station a radio has heard directly in the days remembered (leaving out
        ``but``): km, callsign."""
        first = (now - self.keep).toordinal()
        return max(
            (
                (km, call)
                for day, calls in self.far_by_day.items()
                if day >= first
                for call, km in calls.items()
                if call != but
            ),
            default=(0.0, ""),
        )

    def forget(self, now: datetime) -> None:
        """Drop what is too old to matter, so a long-running station does not fill up."""
        self.far_by_day = {d: v for d, v in self.far_by_day.items() if d >= (now - self.keep).toordinal()}
        self.seen = {k: t for k, t in self.seen.items() if now - t <= self.keep}
        self.fix = {k: v for k, v in self.fix.items() if now - v[2] <= FORGET_FIX}
        for times, within in (
            (self.unreadable, BROKEN_WITHIN),
            (self.plain, BROKEN_WITHIN),
            (self.recent, BURST_WITHIN),
        ):
            for call in [c for c, q in times.items() if not q or now - q[-1] > within]:
                del times[call]

    # ---------------------------------------------------------------- checks
    def _count(self, times: dict[str, deque[datetime]], who: str, ts: datetime, within: timedelta) -> int:
        q = times.setdefault(who, deque())
        q.append(ts)
        while q and ts - q[0] > within:
            q.popleft()
        return len(q)

    def _broken(self, h: Heard) -> list[Finding]:
        ts, src, info, pkt = h.ts, h.src, h.info, h.pkt
        garbled = pkt.type == "other" and _garbled(info)
        if not pkt.error and not garbled:
            return []
        if self._count(self.unreadable, src, ts, BROKEN_WITHIN) < BROKEN_TIMES:
            return []  # one damaged packet is everyday on the air
        if not info.strip():
            return [Finding("broken", "broken", src, "keeps sending packets with nothing in them")]
        why = pkt.error or "garbled"
        text = f'keeps sending packets that cannot be read ({why}): "{_shown(info)}"'
        return [Finding("broken", "broken", src, text)]

    def _type(self, h: Heard) -> list[Finding]:
        ts, src, info, pkt = h.ts, h.src, h.info, h.pkt
        if pkt.error or pkt.third_party or pkt.type not in ("other", "query") or _garbled(info):
            return []
        first = info.lstrip()[:1]
        if first == "<" or not first:
            return []
        if first in _TYPES:
            text = f'sent {_TYPES[first]}, rarely heard: "{_shown(info)}"'
            return [Finding("type", f"type:{first}", src, text)]
        if self._count(self.plain, src, ts, BROKEN_WITHIN) < TEXT_TIMES:
            return []
        text = f'sends text that is not an APRS packet of any kind: "{_shown(info)}"'
        return [Finding("type", "type:text", src, text)]

    def _path(self, h: Heard) -> list[Finding]:
        src, path, radio = h.src, h.path, h.radio
        hops = []
        for p in path.split(","):
            if _Q.match(p):
                break  # what follows is how it reached APRS-IS
            if p:
                hops.append(p.rstrip("*").upper())
        for hop in hops:
            m = _WIDE.match(hop)
            if m:
                n, left = int(m.group(2)), int(m.group(3) or 0)
                if left > n:
                    return [Finding("path", "path:invalid", src, f"uses a path that is not valid ({hop})")]
                if n >= 3:
                    asked = f"{m.group(1)}{n}-{n}"
                    text = f"asks for {n} hops ({asked}); 2 is the usual limit"
                    return [Finding("path", "path:long", src, text)]
            elif hop in _OBSOLETE:
                return [
                    Finding("path", "path:old", src, f"uses a path that went out of use long ago ({hop})")
                ]
        # Without a * nobody repeated it.
        digis = h.route.digipeaters if radio and "*" in path else ()
        if len(digis) >= MANY_DIGIS:
            text = f"was repeated {len(digis)} times before it got here ({', '.join(digis)})"
            return [Finding("path", "path:many", src, text)]
        return []

    def _own_fix(self, pkt: ParsedPacket) -> Position | None:
        """The sender's own position: not an object's, and not one brought in from the internet."""
        if pkt.type != "position" or pkt.third_party or pkt.position is None:
            return None
        return pkt.position

    def _jump(self, h: Heard) -> list[Finding]:
        ts, src, pkt = h.ts, h.src, h.pkt
        pos = self._own_fix(pkt)
        if pos is None or (abs(pos.lat) <= 0.05 and abs(pos.lon) <= 0.05):
            return []
        before = self.fix.get(src)
        self.fix[src] = (pos.lat, pos.lon, ts)
        if before is None or not timedelta(0) < ts - before[2] <= JUMP_WITHIN:
            return []
        km = distance_km(before[0], before[1], pos.lat, pos.lon)
        hours = max((ts - before[2]).total_seconds(), 1.0) / 3600
        if km < JUMP_KM or km / hours < JUMP_KMH:
            return []
        return [
            Finding(
                "jump",
                "jump",
                src,
                f"jumped {format_distance(km, self.units)} in {format_span(ts - before[2])}: a bad position, "
                "or two stations using one callsign",
            )
        ]

    def _far(self, h: Heard) -> list[Finding]:
        ts, src, pkt, radio = h.ts, h.src, h.pkt, h.radio
        pos = self._own_fix(pkt)
        if pos is None or not radio or self.home is None or (abs(pos.lat) <= 0.05 and abs(pos.lon) <= 0.05):
            return []
        if not h.route.direct:
            return []  # a digipeater passed it on: no telling how far the last hop was
        km = distance_km(self.home[0], self.home[1], pos.lat, pos.lon)
        today = self.far_by_day.setdefault(ts.toordinal(), {})
        today[src] = max(km, today.get(src, 0.0))
        # Against every other station: one that drifts away must not raise the bar for itself.
        old, old_call = self.farthest(ts, but=src)
        if km < FAR_MIN_KM or not old or km < old * FAR_BY:
            return []
        text = (
            f"was heard directly from {format_distance(km, self.units)} away, farther than any other "
            f"station in the last {format_span(self.keep)} ({old_call} at {format_distance(old, self.units)})"
        )
        return [Finding("far", "far", src, text)]

    def _flying(self, h: Heard) -> list[Finding]:
        src, pkt = h.src, h.pkt
        pos = self._own_fix(pkt)
        if pos is None or pkt.weather is not None:
            return []  # in a weather report the "speed" is the wind
        mph = (pos.speed_knots or 0.0) * KNOT_MPH
        high = pos.altitude_ft is not None and pos.altitude_ft >= self.altitude_ft
        if mph > MAX_MPH or (not high and mph < self.speed_mph):
            return []
        parts = []
        if pos.altitude_ft is not None and (high or pos.altitude_ft > 0):
            metric = self.units == "km"
            parts.append(
                f"at {pos.altitude_ft * 0.3048:,.0f} m" if metric else f"at {pos.altitude_ft:,.0f} ft"
            )
        if mph >= 1:
            speed = f"{mph * KM_PER_MILE:.0f} km/h" if self.units == "km" else f"{mph:.0f} mph"
            parts.append(f"moving at {speed}")
        return [Finding("flying", "flying", src, f"is {' and '.join(parts)}: a balloon or an aircraft")]

    def _busy(self, h: Heard) -> list[Finding]:
        ts, src = h.ts, h.src
        if not h.radio or h.pkt.third_party:
            return []  # brought in from the internet by an iGate: not this station's transmitting
        n = self._count(self.recent, src, ts, BURST_WITHIN)
        if n < self.burst:
            return []
        return [Finding("busy", "busy", src, f"sent {n} packets in {format_span(BURST_WITHIN)}")]


class UnusualPlugin(Plugin):
    name = "unusual"
    title = "Unusual packets"
    description = (
        "Alerts you when a station sends something out of the ordinary: an odd path, a balloon, "
        "a record distance."
    )
    internet = ""  # none: it reads what the app itself hears

    CHUNK: ClassVar[int] = 2000  # packets of the log learned at a time
    TIDY_S: ClassVar[float] = 3600.0

    async def start(self) -> None:
        setting = self.ctx.setting
        try:
            days = float(setting("days", "7"))
            altitude = float(setting("altitude_ft", "10000"))
            speed = float(setting("speed_mph", "150"))
            burst = int(setting("burst", "20"))
            self.max_per_hour = int(setting("max_per_hour", "6"))
        except ValueError as exc:
            raise PluginError(
                "UNUSUAL_DAYS, UNUSUAL_ALTITUDE_FT, UNUSUAL_SPEED_MPH, UNUSUAL_BURST and "
                "UNUSUAL_MAX_PER_HOUR must be numbers"
            ) from exc
        if days <= 0 or altitude <= 0 or speed <= 0 or burst < 2 or self.max_per_hour < 1:
            raise PluginError("UNUSUAL_DAYS, the limits and UNUSUAL_MAX_PER_HOUR must be more than 0")
        skip = frozenset(c for c in re.split(r"[,\s]+", setting("skip").lower()) if c)
        unknown = sorted(skip - set(CHECKS))
        if unknown:
            raise PluginError(
                f"UNUSUAL_SKIP: there is no check called {unknown[0]} (there are: {', '.join(CHECKS)})"
            )
        if not set(CHECKS) - skip:
            raise PluginError("UNUSUAL_SKIP leaves out every check")
        self.aprsis = self.ctx.flag("aprsis")
        self.detector = Detector(
            mycall=self.ctx.mycall,
            home=self._home(),
            days=days,
            skip=skip,
            altitude_ft=altitude,
            speed_mph=speed,
            burst=burst,
            units="km" if setting("units").lower() == "km" else "mi",
        )
        self.learned: int | None = None  # packets of the log read; None until that is done
        self.waiting: list[tuple[datetime, str, str, str, str, bool]] = []  # heard while learning
        self.raised = 0
        self.held = 0
        self.times: deque[datetime] = deque()  # when the alerts of the last hour were raised
        self.last = ""
        await self._remember()

    async def _remember(self) -> None:
        """Take up the times of the alerts raised in the hour before the app stopped, so that
        UNUSUAL_MAX_PER_HOUR holds across a restart."""
        try:
            kept = await self.ctx.store.get("alert_times")
        except Exception:  # whatever is wrong with what is stored must not keep the plugin off
            self.log.exception("Could not read when the last alerts were raised; starting without it")
            kept = []
        if kept is None:
            return  # nothing was ever stored
        if not isinstance(kept, list):
            self.log.warning("What is stored about the last alerts cannot be read; starting without it")
            kept = []
        # Stored as text.  A number is no time, though it could be read as a date.
        times = [parse_time(t) if isinstance(t, str) else None for t in kept]
        if None in times:
            self.log.warning("Some of the stored times of the last alerts cannot be read; they are left out")
        now = datetime.now(UTC)
        # One from the future (the clock was set back) would hold alerts back for more than an hour.
        self.times = deque(sorted(t for t in times if t is not None and -CLOCK_SLACK <= now - t <= HOUR))
        await self._save()  # without what is over an hour old or could not be read

    async def _save(self) -> None:
        """Remember the times of the last hour's alerts across a restart.  Costs nothing when
        nothing changed."""
        try:
            await self.ctx.store.set("alert_times", [t.isoformat() for t in list(self.times)[-KEEP_TIMES:]])
        except Exception:  # the plugin goes on without it
            self.log.exception("Could not save when the last alerts were raised")

    def _home(self) -> tuple[float, float] | None:
        """Where this station is, as set in Settings (it can change while the app runs)."""
        return self.ctx.my_position()

    def _listening(self) -> dict[str, bool]:
        """The connections whose packets are looked at: id -> is it a radio."""
        out = dict.fromkeys(self.ctx.radios(), True)
        if self.aprsis:
            out |= {c.id: False for c in self.ctx.connections() if c.enabled and c.id not in out}
        return out

    # ---------------------------------------------------------------- learning
    async def learn(self) -> None:
        """Run the packet log through the detector, so what stations here already do is not
        news.  The reading is done off the event loop, a chunk at a time."""
        det = self.detector
        conns = self._listening()
        since = datetime.now(UTC) - det.keep
        count = 0
        if conns:
            async for batch in self.ctx.packet_log(since, connections=sorted(conns), chunk=self.CHUNK):
                count += len(batch)
                await asyncio.to_thread(
                    self._learn, [(p.ts, p.source, p.dest, p.path, p.info, conns[p.via]) for p in batch]
                )
        self._learn(self.waiting)
        self.waiting = []
        self.learned = count

    def _learn(self, batch: list[tuple[datetime, str, str, str, str, bool]]) -> None:
        det = self.detector
        for ts, src, dest, path, info, radio in batch:
            det.news(det.inspect(ts, src, dest, path, info, radio=radio), ts)

    # -------------------------------------------------------------------- live
    async def on_packet(self, p: dict[str, Any]) -> None:
        conns = self._listening()
        via = str(p.get("via") or "")
        if p.get("direction") != "rx" or p.get("duplicate") or via not in conns:
            return
        now = datetime.now(UTC)
        row = (now, str(p.get("source") or ""), str(p.get("dest") or ""), str(p.get("path") or ""))
        info = str(p.get("info") or "")
        if self.learned is None:
            self.waiting.append((*row, info, conns[via]))
            return
        det = self.detector
        det.home = self._home()
        fresh = det.news(det.inspect(*row, info, radio=conns[via]), now)
        if not fresh:
            return
        who = fresh[0].who
        if self.ctx.is_muted(who):
            return
        while self.times and now - self.times[0] > HOUR:
            self.times.popleft()
        if len(self.times) >= self.max_per_hour:
            self.held += 1
            return
        self.times.append(now)
        text = f"{who} " + "; it also ".join(f.text for f in fresh)
        heard_on = self.ctx.connection_names(via)
        raw = f"{row[1]}>{row[2]}{',' + row[3] if row[3] else ''}:{_shown(info, 200)}"
        await self.ctx.alert(who, text, detail=f"🧐 {text}\nHeard on {heard_on}:\n{raw}")
        self.raised += 1
        self.last = text
        await self._save()

    async def run(self) -> None:
        if self.learned is None:
            await self.learn()
        while True:
            await asyncio.sleep(self.TIDY_S)
            self.detector.forget(datetime.now(UTC))

    def status(self) -> dict[str, Any]:
        det = self.detector
        names = {c.id: c.name for c in self.ctx.connections()}
        conns = self._listening()
        out: dict[str, Any] = {
            "Looking at": ", ".join(names.get(c, c) for c in conns)
            or "nothing: no radio connection is switched on",
            "Checks": ", ".join(det.on),
            "Learned from": "reading the packet log…"
            if self.learned is None
            else f"{self.learned} packets of the last {format_span(det.keep)}",
            "Alerts raised": self.raised,
        }
        if self.held:
            out[f"Held back (over {self.max_per_hour} an hour)"] = self.held
        far_km, far_call = det.farthest(datetime.now(UTC))
        if far_km and "far" in det.on:
            out["Farthest heard directly"] = f"{far_call}, {format_distance(far_km, det.units)}"
        if self.last:
            out["Last"] = self.last
        return out
