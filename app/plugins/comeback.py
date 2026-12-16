"""Comeback alerts: tell the operator when a watched callsign is heard again after a long
silence.  Made for balloons, which drop out of range for days and turn up anywhere.

Which callsigns: the watch list on the Settings page, plus COMEBACK_CALLS.  So that a return is
heard wherever it happens, the plugin also asks the APRS-IS connections for those callsigns
worldwide, on top of the usual area.

Settings (environment variables):

    COMEBACK_CALLS        more callsigns to follow, separated by commas; * stands for anything
    COMEBACK_WATCH_LIST   "false" to leave the Settings page's watch list out (default: true)
    COMEBACK_AFTER_HOURS  how long a callsign must have been silent (default: 24)
    COMEBACK_FIRST        "false" to say nothing the first time a callsign is ever heard
    COMEBACK_APRSIS       "false" to leave the APRS-IS filter alone (default: true)
"""

from __future__ import annotations

import fnmatch
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from app.plugins.base import Plugin, PluginError

# What may go in an APRS-IS filter: a callsign or object name, with * as a wildcard.
_FILTERABLE = re.compile(r"^[A-Z0-9*-]{1,12}$")
MIN_FIXED = 4  # a pattern needs this many characters before its first * to be asked of APRS-IS
MAX_FILTER_CALLS = 40  # APRS-IS servers cut a login line that is too long


def too_broad(pattern: str) -> bool:
    """ "K3*" asked of APRS-IS would bring in every K3 station on earth."""
    return "*" in pattern and len(pattern.split("*", 1)[0]) < MIN_FIXED


def span(gap: timedelta) -> str:
    hours = int(gap.total_seconds() // 3600)
    if hours >= 48:
        return f"{hours // 24} days" + (f" {hours % 24} h" if hours % 24 else "")
    if hours >= 1:
        return f"{hours} h"
    return f"{int(gap.total_seconds() // 60)} min"


def parse_time(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


class ComebackPlugin(Plugin):
    name = "comeback"
    title = "Comeback alerts"
    description = "Alerts you when a watched callsign is heard again after a long silence."
    internet = (
        "Hears the callsigns it follows anywhere in the world through an APRS-IS connection. "
        "Without one it still alerts, but only for what your own radios hear."
    )
    internet_required = False

    async def start(self) -> None:
        try:
            self.after = timedelta(hours=float(self.ctx.setting("after_hours", "24")))
        except ValueError as exc:
            raise PluginError("COMEBACK_AFTER_HOURS must be a number of hours") from exc
        if self.after <= timedelta(0):
            raise PluginError("COMEBACK_AFTER_HOURS must be more than 0")
        self.own = [c.upper() for c in re.split(r"[,\s]+", self.ctx.setting("calls")) if c]
        self.use_watch_list = self.ctx.flag("watch_list", True)
        self.announce_first = self.ctx.flag("first", True)
        self.use_aprsis = self.ctx.flag("aprsis", True)
        self.patterns: list[str] = []
        self.unasked: list[str] = []  # patterns not put in the APRS-IS filter, and why not
        self.filter = ""
        self.last_heard: dict[str, datetime] = {}  # name -> when it was last heard
        self.raised = 0
        self.ready = False
        await self._follow(self.ctx.station.cfg.watch_calls)

    async def on_config(self, cfg: dict[str, Any]) -> None:
        """The watch list may have been edited on the Settings page."""
        await self._follow(str(cfg.get("watch_calls") or ""))

    async def _follow(self, watch_list: str) -> None:
        listed = [p.strip().upper() for p in watch_list.splitlines()] if self.use_watch_list else []
        patterns = list(dict.fromkeys(p for p in [*self.own, *listed] if p))
        if patterns == self.patterns and self.ready:
            return
        self.patterns, self.ready = patterns, True
        # What the app already knows about them.  A callsign not in here has never been heard,
        # or so long ago that the app has forgotten it.
        known = await self.ctx.find_stations(*patterns) if patterns else []
        for st in known:
            when = parse_time(st["last_heard"])
            if when is not None:
                self.last_heard.setdefault(st["name"], when)
        self.last_heard = {n: t for n, t in self.last_heard.items() if self._matches(n)}
        await self._ask_aprsis()

    def _matches(self, *names: str | None) -> bool:
        return any(fnmatch.fnmatchcase(n.upper(), p) for p in self.patterns for n in names if n)

    async def _ask_aprsis(self) -> None:
        self.unasked = []
        calls: list[str] = []
        for p in self.patterns:
            if not _FILTERABLE.match(p):
                self.unasked.append(f"{p} (not a callsign)")
            elif too_broad(p):
                self.unasked.append(f"{p} (too broad: needs {MIN_FIXED} characters before the *)")
            elif len(calls) >= MAX_FILTER_CALLS:
                self.unasked.append(f"{p} (more than {MAX_FILTER_CALLS})")
            else:
                calls.append(p)
        # b/ passes what those callsigns send; o/ passes objects of those names.
        joined = "/".join(calls)
        self.filter = f"b/{joined} o/{joined}" if calls and self.use_aprsis else ""
        await self.ctx.add_aprsis_filter(self.filter)

    async def on_station(self, st: dict[str, Any]) -> None:
        name = st["name"]
        if st.get("local") or name.upper() == self.ctx.mycall or not self._matches(name, st.get("source")):
            return
        now = parse_time(st.get("last_heard"))
        if now is None:
            return
        before = self.last_heard.get(name)
        if before is not None and now <= before:
            return  # the same packet again, from a second connection
        self.last_heard[name] = now
        if before is None:
            if not self.announce_first:
                return
            text = f"{name} heard for the first time, or the first in a long while"
        elif now - before >= self.after:
            text = f"{name} is back after {span(now - before)}: last heard {before:%b %-d %H:%M} UTC"
        else:
            return
        if st.get("lat") is not None and st.get("lon") is not None:
            text += f", now at {st['lat']:.3f}, {st['lon']:.3f}"
        # Which connections heard this packet: not the ones that heard it days ago.
        fresh = [
            conn
            for conn, when in (st.get("heard_on") or {}).items()
            if (heard := parse_time(when)) is not None and now - heard < timedelta(minutes=1)
        ]
        if fresh:
            text += f" (heard on {self.ctx.connection_names(','.join(fresh))})"
        await self.ctx.alert(name, text)
        self.raised += 1

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "Following": ", ".join(self.patterns)
            or "nothing yet: add callsigns to the watch list in Settings",
            "Alerts when silent for": span(self.after),
            "Alerts raised": self.raised,
        }
        now = datetime.now(UTC)
        gaps = ((now - t, n) for n, t in self.last_heard.items())
        silent = sorted((g for g in gaps if g[0] >= self.after), reverse=True)
        if silent:
            out["Silent now"] = ", ".join(f"{n} ({span(gap)})" for gap, n in silent[:8])
        never = [p for p in self.patterns if "*" not in p and p not in self.last_heard]
        if never:
            out["Never heard"] = ", ".join(never[:12])
        if self.filter:
            out["Asked of APRS-IS"] = self.filter
        if self.unasked and self.use_aprsis:
            out["Not asked of APRS-IS"] = "; ".join(self.unasked)
        return out
