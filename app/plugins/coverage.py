"""Noise and coverage watch: tell the operator when a radio hears clearly less than is usual
for the time of day.

Every quarter of an hour it counts, for each radio, the packets, the stations and the stations
heard directly in the last few hours, and compares them with the same hours on earlier days.
Traffic follows the clock, so "usual" is always the same time of day, never a daily average.
A raised noise floor, a failing antenna or a bad feedline all show up this way long before the
radio goes completely quiet (which the app warns about by itself).

Which radios are low is remembered across a restart: one that is still low afterwards is not
announced a second time, and it is still said when it is back to usual.

Settings (environment variables):

    COVERAGE_WINDOW_HOURS   how many hours are judged at a time (default: 3)
    COVERAGE_BELOW_PERCENT  alert below this share of the usual level (default: 50)
    COVERAGE_MIN_USUAL      packets that must be usual in the window before it is judged
                            (default: 20)
    COVERAGE_CONNECTIONS    radios to watch, by name or id, separated by commas (default: all)
    COVERAGE_UNITS          "km" for distances in km (default: miles)
"""

from __future__ import annotations

import asyncio
import re
import statistics
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

from app.plugins import (
    Connection,
    HeardSummary,
    Plugin,
    PluginError,
    distance_km,
    format_distance,
    format_span,
    parse_time,
)

MIN_DAYS = 3  # earlier days to compare with before "usual" means anything
MAX_DAYS = 7
MIN_USUAL_DIRECT = 6  # stations usually heard directly before their number is judged
RECOVER_POINTS = 15  # how far above the limit it must climb before "back to usual"


class CoveragePlugin(Plugin):
    name = "coverage"
    title = "Noise and coverage watch"
    description = "Alerts you when a radio hears clearly less than is usual for the time of day."
    internet = ""  # none: it counts what the radios themselves hear

    CHECK_S: ClassVar[float] = 900.0
    FIRST_CHECK_S: ClassVar[float] = 60.0

    async def start(self) -> None:
        try:
            self.window = timedelta(hours=float(self.ctx.setting("window_hours", "3")))
            self.below = float(self.ctx.setting("below_percent", "50"))
            self.min_usual = float(self.ctx.setting("min_usual", "20"))
        except ValueError as exc:
            raise PluginError(
                "COVERAGE_WINDOW_HOURS, COVERAGE_BELOW_PERCENT and COVERAGE_MIN_USUAL must be numbers"
            ) from exc
        if not timedelta(minutes=30) <= self.window <= timedelta(hours=12):
            raise PluginError("COVERAGE_WINDOW_HOURS must be between 0.5 and 12")
        if not 1 <= self.below <= 95:
            raise PluginError("COVERAGE_BELOW_PERCENT must be between 1 and 95")
        self.only = [c.upper() for c in re.split(r"[,\s]+", self.ctx.setting("connections")) if c]
        self.units = "km" if self.ctx.setting("units").lower() == "km" else "mi"
        self.low: dict[tuple[str, str], datetime] = {}  # (connection id, "packets" | "direct") -> since
        self.report: dict[str, str] = {}  # connection name -> what the last check found
        self.checked: datetime | None = None
        self.raised = 0
        await self._remember()

    async def _remember(self) -> None:
        """Take up the levels that were low when the app stopped, so that a radio that is still
        low is not announced a second time and one that has recovered is still said to be back."""
        try:
            kept = await self.ctx.store.get("low")
        except Exception:  # whatever is wrong with what is stored must not keep the plugin off
            self.log.exception("Could not read which radios were low; starting without it")
            kept = {}
        if kept is None:
            return  # nothing was ever stored
        if not isinstance(kept, dict):
            self.log.warning("What is stored about low radios cannot be read; starting without it")
            kept = {}
        # Stored as "<connection id>|packets" or "<connection id>|direct" -> since when, as text.
        radios = {c.id for c in self.ctx.connections() if c.radio}
        for name, since in kept.items():
            conn, _, what = name.rpartition("|")
            when = parse_time(since) if isinstance(since, str) else None
            if conn in radios and what in ("packets", "direct") and when is not None:
                self.low[(conn, what)] = when
        await self._save()  # without what could not be read, or belongs to a radio that is gone

    async def _save(self) -> None:
        """Remember the low levels across a restart.  Costs nothing when nothing changed."""
        try:
            await self.ctx.store.set(
                "low", {f"{conn}|{what}": since.isoformat() for (conn, what), since in self.low.items()}
            )
        except Exception:  # the watch goes on without it
            self.log.exception("Could not save which radios are low")

    def _watched(self) -> dict[str, str]:
        found = self.ctx.radios()
        if self.only:
            found = {i: n for i, n in found.items() if i.upper() in self.only or n.upper() in self.only}
        return found

    async def run(self) -> None:
        await asyncio.sleep(self.FIRST_CHECK_S)
        while True:
            await self.check()
            await asyncio.sleep(self.CHECK_S)

    async def check(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        state = {c.id: c for c in self.ctx.connections()}
        report: dict[str, str] = {}
        for conn, name in self._watched().items():
            report[name] = await self._check_radio(conn, name, state.get(conn), now)
        self.report, self.checked = report, now

    async def _usual(self, conn: str, now: datetime) -> list[HeardSummary]:
        """What the radio heard in the same hours of each earlier day there is a record of."""
        first = (await self.ctx.log_range([conn])).oldest
        if first is None:
            return []
        days = []
        for back in range(1, MAX_DAYS + 1):
            start = now - self.window - timedelta(days=back)
            if start < first:
                break
            days.append(await self.ctx.heard_between(conn, start, now - timedelta(days=back)))
        return days

    async def _farthest(self, calls: Collection[str]) -> tuple[float, str] | None:
        """How far the farthest of these stations is from this station's own position, in km,
        and which one it is.  None when this station has no position set, or none of them has
        one."""
        home = self.ctx.my_position()
        if home is None or not calls:
            return None
        spots = await self.ctx.positions(calls)
        return max(((distance_km(*home, *at), call) for call, at in spots.items()), default=None)

    async def _check_radio(self, conn: str, name: str, conn_state: Connection | None, now: datetime) -> str:
        over = f"in the last {format_span(self.window)}"
        cur = await self.ctx.heard_between(conn, now - self.window, now)
        far = await self._farthest(cur.direct)
        reach = f", farthest direct {format_distance(far[0], self.units)} ({far[1]})" if far else ""
        seen = (
            f"{cur.packets} packets from {len(cur.stations)} stations "
            f"({len(cur.direct)} direct) {over}{reach}"
        )
        if conn_state is None or not conn_state.connected or conn_state.connected_since is None:
            return f"{seen}; not judged: the radio is not connected"
        # By the clock, not by ``now``: how long the radio has really been connected.
        if datetime.now(UTC) - conn_state.connected_since < self.window:
            return f"{seen}; not judged yet: connected for less than {format_span(self.window)}"
        days = await self._usual(conn, now)
        if len(days) < MIN_DAYS:
            return f"{seen}; not judged yet: needs {MIN_DAYS} earlier days to compare with, has {len(days)}"
        usual_packets = statistics.median(d.packets for d in days)
        usual_stations = statistics.median(len(d.stations) for d in days)
        usual_direct = statistics.median(len(d.direct) for d in days)
        usual = (
            f"usual at this time of day: {usual_packets:.0f} from {usual_stations:.0f} "
            f"({usual_direct:.0f} direct)"
        )
        if usual_packets < self.min_usual:
            return f"{seen}; {usual}; not judged: too little is usual now to tell"
        pct = 100 * cur.packets / usual_packets
        direct_pct = 100 * len(cur.direct) / usual_direct if usual_direct >= MIN_USUAL_DIRECT else None
        if conn_state.warning:
            return f"{seen}; {usual}; the app's own warning for a quiet radio is up"

        packets_low = await self._judge(
            (conn, "packets"),
            pct,
            name,
            f"{name} is hearing less than usual: {cur.packets} packets from {len(cur.stations)} stations "
            f"{over}, where about {usual_packets:.0f} from {usual_stations:.0f} is usual at this time of "
            "day. Noise, the antenna or the feedline are the usual causes.",
            f"{name} is back to its usual level: {cur.packets} packets from {len(cur.stations)} stations "
            f"{over}.",
            now,
        )
        direct_low = False
        if direct_pct is not None and not packets_low:
            direct_low = await self._judge(
                (conn, "direct"),
                direct_pct,
                name,
                f"{name} is hearing fewer stations directly than usual: {len(cur.direct)} {over}, where "
                f"about {usual_direct:.0f} is usual at this time of day. Its reach has shrunk: look "
                "for noise or an antenna problem.",
                f"{name} hears its usual number of stations directly again: {len(cur.direct)} {over}.",
                now,
            )
        verdict = f"{pct:.0f}% of usual"
        if packets_low:
            verdict += ", LOW"
        elif direct_low:
            verdict += ", but few stations directly"
        return f"{seen}; {usual}; {verdict}"

    async def _judge(
        self, key: tuple[str, str], pct: float, name: str, low_text: str, back_text: str, now: datetime
    ) -> bool:
        """Raise an alert when a level drops below the limit, and another when it is back."""
        if key in self.low:
            if pct < self.below + RECOVER_POINTS:
                return True
            del self.low[key]
            try:
                await self.ctx.alert(name, back_text)
                self.raised += 1
            finally:
                await self._save()
            return False
        if pct >= self.below:
            return False
        self.low[key] = now
        try:
            await self.ctx.alert(name, low_text)
            self.raised += 1
        finally:
            await self._save()
        return True

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = dict(self.report)
        if not self.report:
            names = ", ".join(self._watched().values())
            out["Watching"] = f"{names}: first check a minute after the app starts" if names else "no radio"
        out["Alerts below"] = f"{self.below:.0f}% of what is usual at the same time of day"
        if self.checked is not None:
            out["Last checked"] = f"{format_span(datetime.now(UTC) - self.checked)} ago"
        out["Alerts raised"] = self.raised
        return out
