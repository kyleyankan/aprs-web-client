"""Digipeater watch: tell the operator when a digipeater the station depends on has not been
heard for a while, and when it is back.

"Heard" means one of your radios received a transmission from that digipeater itself: its own
beacon, or somebody's packet it repeated.  A copy that came through APRS-IS does not count.

Which digipeaters: the ones that repeat the most of what your radios hear, picked from the heard
log, plus any in DIGIWATCH_CALLS.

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

from sqlalchemy import func, select

from app.models import HeardStation, Packet
from app.plugins._heard import radios, span
from app.plugins.base import Plugin, PluginError
from app.services import heard

MIN_RELAYS = 20  # packets a digipeater must have repeated to us, this month and last, to be picked
RADIO_ALIVE = timedelta(hours=1)  # a radio that heard nothing lately says nothing about a digipeater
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
        # One that was already silent when the app started is shown, not announced again.
        now = datetime.now(UTC)
        self.down = {c: t for c, t in self.last_heard.items() if now - t >= self.after}

    @property
    def watched(self) -> list[str]:
        return list(dict.fromkeys([*self.own, *self.picked]))

    async def choose(self) -> None:
        """Pick the digipeaters that repeat the most to our radios, and learn when each
        watched one was last heard."""
        station = self.ctx.station
        ids = sorted(radios(station))
        if not ids:
            self.picked = []
            return
        month = heard.month_of(datetime.now(UTC))
        async with station.sm() as s:
            if self.auto and self.top:
                relayed = func.sum(HeardStation.relayed)
                q = (
                    select(HeardStation.call)
                    .where(
                        HeardStation.conn.in_(ids),
                        HeardStation.month >= month - 1,
                        HeardStation.call != station.mycall,
                    )
                    .group_by(HeardStation.call)
                    .having(relayed >= MIN_RELAYS)
                    .order_by(relayed.desc(), HeardStation.call)
                    .limit(self.top)
                )
                self.picked = [c for (c,) in (await s.execute(q)).all()]
            watched = self.watched
            if watched:
                q2 = (
                    select(HeardStation.call, func.max(HeardStation.last_heard))
                    .where(HeardStation.conn.in_(ids), HeardStation.call.in_(watched))
                    .group_by(HeardStation.call)
                )
                for call, when in (await s.execute(q2)).all():
                    if when is not None:
                        when = when if when.tzinfo else when.replace(tzinfo=UTC)
                        self.last_heard[call] = max(when, self.last_heard.get(call, when))
            if self.last_radio_packet is None:
                q3 = select(func.max(Packet.ts)).where(Packet.direction == "rx", Packet.via.in_(ids))
                latest = (await s.execute(q3)).scalar_one_or_none()
                if latest is not None:
                    self.last_radio_packet = latest if latest.tzinfo else latest.replace(tzinfo=UTC)
        for call in [c for c in self.down if c not in watched]:
            del self.down[call]

    async def on_packet(self, p: dict[str, Any]) -> None:
        if p.get("direction") != "rx" or p.get("via") not in radios(self.ctx.station):
            return
        now = datetime.now(UTC)
        self.last_radio_packet = now
        route = heard.route(str(p.get("source") or ""), str(p.get("path") or ""))
        call = route.last if route.radio else None
        if call is None or call not in self.watched:
            return
        self.last_heard[call] = now
        if call in self.down:
            away = now - self.down.pop(call)
            await self.ctx.alert(call, f"{call} is back: your radios hear it again after {span(away)}.")
            self.raised += 1

    async def check(self, now: datetime | None = None) -> None:
        """Announce every watched digipeater that has just passed the silence limit."""
        now = now or datetime.now(UTC)
        if self.last_radio_packet is None or now - self.last_radio_packet > RADIO_ALIVE:
            return  # the radios hear nothing at all: that is not the digipeaters' doing
        for call in self.watched:
            last = self.last_heard.get(call)
            if last is None or call in self.down or now - last < self.after:
                continue
            self.down[call] = last
            await self.ctx.alert(
                call,
                f"{call} has not been heard by your radios for {span(now - last)} "
                f"(last on {last:%b %-d at %H:%M} UTC). It repeats much of what you hear: if others "
                "still hear it, check your antenna.",
            )
            self.raised += 1

    async def run(self) -> None:
        since_choice = 0.0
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
            return f"{call} (not heard yet)" if last is None else f"{call} ({span(now - last)} ago)"

        out: dict[str, Any] = {
            "Watching": ", ".join(line(c) for c in watched if c not in self.down)
            or ("nothing yet: the heard log needs a few days" if not watched else "none of them heard"),
            "Alerts when silent for": span(self.after),
            "Alerts raised": self.raised,
        }
        if self.down:
            out["Silent now"] = ", ".join(f"{c} (for {span(now - t)})" for c, t in self.down.items())
        if self.picked:
            out["Picked from the heard log"] = ", ".join(self.picked)
        if not radios(self.ctx.station):
            out["Problem"] = "no radio connection is switched on"
        return out
