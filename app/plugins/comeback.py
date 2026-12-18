"""Comeback alerts: tell the operator when a watched callsign is heard again after a long
silence.  Made for balloons, which drop out of range for days and turn up anywhere.

Which callsigns: the watch list on the Settings page, plus COMEBACK_CALLS.  So that a return is
heard wherever it happens, the plugin also asks the APRS-IS connections for those callsigns
worldwide, on top of the usual area.

When each callsign was last heard is kept across a restart, so one that has been silent for so
long that the app itself has forgotten it still comes back with its real silence.

Settings (environment variables):

    COMEBACK_CALLS        more callsigns to follow, separated by commas; * stands for anything
    COMEBACK_WATCH_LIST   "false" to leave the Settings page's watch list out (default: true)
    COMEBACK_AFTER_HOURS  how long a callsign must have been silent (default: 24)
    COMEBACK_FIRST        "false" to say nothing the first time a callsign is ever heard
    COMEBACK_APRSIS       "false" to leave the APRS-IS filter alone (default: true)
"""

from __future__ import annotations

import asyncio
import fnmatch
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from app.plugins import Plugin, PluginError, parse_time

# What may go in an APRS-IS filter: a callsign or object name, with * as a wildcard.
_FILTERABLE = re.compile(r"^[A-Z0-9*-]{1,12}$")
MIN_FIXED = 4  # a pattern needs this many characters before its first * to be asked of APRS-IS
MAX_FILTER_CALLS = 40  # APRS-IS servers cut a login line that is too long
# What is kept across a restart, in the plugin's store: {name: when it was last heard}.
STORE_KEY = "last_heard"
REMEMBER = 500  # the most names kept there: those heard last
SAVE_EVERY = 600.0  # seconds between saves when no alert was raised
AHEAD = timedelta(minutes=5)  # a saved time later than this from now cannot be right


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
        self.save_failed = False
        await self._follow(self.ctx.watch_calls(), await self._remembered())

    async def run(self) -> None:
        """Saves the times now and then, so that little is lost when the app is stopped hard."""
        while True:
            await asyncio.sleep(SAVE_EVERY)
            await self._save()

    async def stop(self) -> None:
        await self._save()

    async def on_config(self, cfg: dict[str, Any]) -> None:
        """The watch list may have been edited on the Settings page."""
        await self._follow(self.ctx.watch_calls())

    async def _remembered(self) -> dict[str, datetime]:
        """What an earlier run saved: name -> when it was last heard.  Whatever cannot be read
        (a value from another version, a row edited by hand) is left out: the plugin then knows
        as much as it did before it kept anything."""
        out: dict[str, datetime] = {}
        try:
            stored = await self.ctx.store.get(STORE_KEY)
            if stored is None:
                return out
            if not isinstance(stored, dict):
                raise TypeError(f"expected names and times, found {type(stored).__name__}")
            latest = datetime.now(UTC) + AHEAD
            for name, value in stored.items():
                when = parse_time(value) if isinstance(value, str) else None
                if when is not None and when <= latest:
                    out[name] = when.astimezone(UTC)  # the alert gives it as UTC
            if len(out) < len(stored):
                self.log.warning(
                    "%d of the %d saved times could not be used and were left out",
                    len(stored) - len(out),
                    len(stored),
                )
        except Exception as exc:  # what was saved must never keep the plugin from starting
            self.log.warning("The saved times could not be read (%s); starting without them", exc)
            return {}
        return out

    async def _save(self) -> None:
        """Keep the times for the next start.  Costs nothing when none has changed."""
        newest = sorted(self.last_heard.items(), key=lambda item: (item[1], item[0]), reverse=True)
        try:
            await self.ctx.store.set(STORE_KEY, {n: t.isoformat() for n, t in newest[:REMEMBER]})
        except Exception as exc:  # the alerts matter more than what is kept for the next start
            if not self.save_failed:
                self.log.warning("The times could not be saved for the next start: %s", exc)
            self.save_failed = True
        else:
            self.save_failed = False

    async def _follow(self, watch_list: list[str], remembered: Mapping[str, datetime] | None = None) -> None:
        listed = [p.strip().upper() for p in watch_list] if self.use_watch_list else []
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
        # A callsign the app has forgotten since still has the time an earlier run saved.  What
        # the app knows always rules: a saved time is only for a name it no longer has.
        have = {st["name"] for st in known}
        for name, when in (remembered or {}).items():
            if name not in have:
                self.last_heard.setdefault(name, when)
        self.last_heard = {n: t for n, t in self.last_heard.items() if self._matches(n)}
        await self._ask_aprsis()
        await self._save()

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
        await self._save()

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
