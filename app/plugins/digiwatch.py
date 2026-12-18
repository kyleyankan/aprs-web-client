"""Digipeater watch: tell the operator when a digipeater the station depends on has not been
heard for a while, and when it is back.

"Heard" means one of your radios received a transmission from that digipeater itself: its own
beacon, or somebody's packet it repeated.  A copy that came through APRS-IS does not count.

Which digipeaters: the ones that repeat the most of what your radios hear, picked from the heard
log, plus any in DIGIWATCH_CALLS.

Which ones it has said are silent is remembered across a restart, so none is announced twice.
One that passed the limit while the app was stopped is announced once the app runs again.

Settings (environment variables):

    DIGIWATCH_CALLS        callsigns to watch, separated by commas
    DIGIWATCH_AUTO         "false" to watch only DIGIWATCH_CALLS (default: true)
    DIGIWATCH_TOP          how many digipeaters to pick automatically (default: 5)
    DIGIWATCH_AFTER_HOURS  how long one must be silent before the alert (default: 6)
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

from app.plugins import Plugin, PluginError, format_span, parse_time, read_path

MIN_RELAYS = 20  # packets a digipeater must have repeated to us, this month and last, to be picked
RADIO_ALIVE = timedelta(hours=1)  # a radio that heard nothing lately says nothing about a digipeater
HEARD_LOG_LAG = timedelta(minutes=5)  # how far the heard log can be behind the radios
_CALL = re.compile(r"^[A-Z0-9]{1,9}(-[A-Z0-9]{1,2})?$")


class DigiWatchPlugin(Plugin):
    name = "digiwatch"
    title = "Digipeater watch"
    description = "Alerts you when a digipeater your radios rely on goes silent, and when it is back."
    internet = ""  # none: only what the radios hear counts, never APRS-IS

    CHECK_S: ClassVar[float] = 300.0  # how often to look for one that has gone silent
    CHOOSE_S: ClassVar[float] = 3600.0  # how often to pick the digipeaters again

    async def start(self) -> None:
        try:
            self.after = timedelta(hours=float(self.ctx.setting("after_hours", "6")))
            self.top = int(self.ctx.setting("top", "5"))
        except ValueError as exc:
            raise PluginError("DIGIWATCH_AFTER_HOURS and DIGIWATCH_TOP must be numbers") from exc
        if self.after <= timedelta(0) or self.top < 0:
            raise PluginError("DIGIWATCH_AFTER_HOURS must be more than 0")
        self.own = [c.upper() for c in re.split(r"[,\s]+", self.ctx.setting("calls")) if c]
        bad = [c for c in self.own if not _CALL.match(c)]
        if bad:
            raise PluginError(f"DIGIWATCH_CALLS: {bad[0]} is not a callsign")
        self.auto = self.ctx.flag("auto", True)
        self.picked: list[str] = []  # chosen from the heard log
        self.last_heard: dict[str, datetime] = {}
        self.down: dict[str, datetime] = {}  # silent ones we have said so about -> last heard
        self.last_radio_packet: datetime | None = None
        self.raised = 0
        await self.choose()
        now = datetime.now(UTC)
        stored = await self._stored()
        if not self.ctx.radios():
            # With no radio switched on nothing can be judged: keep what was said before as it
            # is, so switching a radio back on does not announce those again.
            self.down = stored or {}
            return
        if stored is None:
            # Nothing is remembered from an earlier run: one that is already silent is shown,
            # not announced.
            self.down = {c: t for c, t in self.last_heard.items() if now - t >= self.after}
        else:
            # The ones it had said so about before the app stopped, as far as they are still
            # watched and still silent, are shown and not announced again.  One that passed the
            # limit while the app was stopped is not among them: the first check says so.  Nor
            # is one heard again since it was announced (the heard log runs a few minutes
            # behind): it came back and went silent again while the app was stopped.
            watched = self.watched
            self.down = {
                c: last
                for c, t in stored.items()
                if c in watched
                and now - (last := self.last_heard.get(c, t)) >= self.after
                and last <= t + HEARD_LOG_LAG
            }
        await self._save()

    async def _stored(self) -> dict[str, datetime] | None:
        """The silent digipeaters an earlier run said so about, each with when it was last
        heard.  None when nothing usable is stored, as on the first run ever."""
        try:
            kept = await self.ctx.store.get("down")
        except Exception:  # whatever is wrong with what is stored must not keep the plugin off
            self.log.exception("Could not read which digipeaters were silent; starting without it")
            return None
        if kept is None:
            return None
        if not isinstance(kept, dict):
            self.log.warning("What is stored about silent digipeaters cannot be read; starting without it")
            return None
        # Times are stored as text; one that cannot be read is left out.
        times = {c: parse_time(t) for c, t in kept.items() if isinstance(t, str)}
        return {c: t for c, t in times.items() if t is not None}

    async def _save(self) -> None:
        """Remember the silent ones across a restart.  Costs nothing when nothing changed."""
        try:
            await self.ctx.store.set("down", {c: t.isoformat() for c, t in self.down.items()})
        except Exception:  # the watch goes on without it
            self.log.exception("Could not save which digipeaters are silent")

    @property
    def watched(self) -> list[str]:
        return list(dict.fromkeys([*self.own, *self.picked]))

    async def choose(self) -> None:
        """Pick the digipeaters that repeat the most to our radios, and learn when each
        watched one was last heard."""
        ids = sorted(self.ctx.radios())
        if not ids:
            self.picked = []
            return
        if self.auto and self.top:
            # This month and last.
            busiest = await self.ctx.heard_log(months=2, min_relayed=MIN_RELAYS, limit=self.top)
            self.picked = [e.call for e in busiest]
        watched = self.watched
        if watched:
            for e in await self.ctx.heard_log(watched, months=0):
                if e.last_heard is not None:
                    self.last_heard[e.call] = max(e.last_heard, self.last_heard.get(e.call, e.last_heard))
        if self.last_radio_packet is None:
            self.last_radio_packet = (await self.ctx.log_range(ids)).newest
        dropped = [c for c in self.down if c not in watched]
        for call in dropped:
            del self.down[call]
        if dropped:
            await self._save()

    async def on_packet(self, p: dict[str, Any]) -> None:
        if p.get("direction") != "rx" or p.get("via") not in self.ctx.radios():
            return
        now = datetime.now(UTC)
        self.last_radio_packet = now
        # Whose transmission the radio picked up: the sender's, or the last digipeater's.
        call = read_path(str(p.get("source") or ""), str(p.get("path") or "")).heard_from
        if call is None or call not in self.watched:
            return
        self.last_heard[call] = now
        if call in self.down:
            away = now - self.down.pop(call)
            try:
                await self.ctx.alert(
                    call, f"{call} is back: your radios hear it again after {format_span(away)}."
                )
                self.raised += 1
            finally:
                await self._save()

    async def check(self, now: datetime | None = None) -> None:
        """Announce every watched digipeater that has just passed the silence limit."""
        now = now or datetime.now(UTC)
        if self.last_radio_packet is None or now - self.last_radio_packet > RADIO_ALIVE:
            return  # the radios hear nothing at all: that is not the digipeaters' doing
        said = False
        try:
            for call in self.watched:
                last = self.last_heard.get(call)
                if last is None or call in self.down or now - last < self.after:
                    continue
                self.down[call], said = last, True
                await self.ctx.alert(
                    call,
                    f"{call} has not been heard by your radios for {format_span(now - last)} "
                    f"(last on {last:%b %-d at %H:%M} UTC). It repeats much of what you hear: if others "
                    "still hear it, check your antenna.",
                )
                self.raised += 1
        finally:
            if said:  # also when an alert failed: what is remembered is what is shown
                await self._save()

    async def run(self) -> None:
        # The heard log runs a few minutes behind the radios, so what was heard just before the
        # app stopped is in it only now: it is read again before the first check.
        since_choice = self.CHOOSE_S
        while True:
            await asyncio.sleep(self.CHECK_S)
            since_choice += self.CHECK_S
            if since_choice >= self.CHOOSE_S:
                since_choice = 0.0
                await self.choose()
            await self.check()

    def status(self) -> dict[str, Any]:
        now = datetime.now(UTC)
        watched = self.watched

        def line(call: str) -> str:
            last = self.last_heard.get(call)
            return f"{call} (not heard yet)" if last is None else f"{call} ({format_span(now - last)} ago)"

        out: dict[str, Any] = {
            "Watching": ", ".join(line(c) for c in watched if c not in self.down)
            or ("nothing yet: the heard log needs a few days" if not watched else "none of them heard"),
            "Alerts when silent for": format_span(self.after),
            "Alerts raised": self.raised,
        }
        if self.down:
            out["Silent now"] = ", ".join(f"{c} (for {format_span(now - t)})" for c, t in self.down.items())
        if self.picked:
            out["Picked from the heard log"] = ", ".join(self.picked)
        if not self.ctx.radios():
            out["Problem"] = "no radio connection is switched on"
        return out
