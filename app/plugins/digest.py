"""Daily digest: once a day, a summary of the last 24 hours as an alert on the bell, with a
longer version for plugins that pass alerts on (the Telegram bridge posts it in your chat).

What it reports: packets and stations heard, in all and per connection; stations never heard
before; the farthest station a radio heard directly; messages; alerts; and any trouble that is
showing now.

When the last digest went out is remembered, so a restart that morning does not send it again.

Settings (environment variables):

    DIGEST_AT     when to send it, as HH:MM (default: 08:00)
    DIGEST_TZ     the time zone DIGEST_AT is in, such as America/New_York (default: the TZ
                  variable, else UTC)
    DIGEST_UNITS  "km" for distances in km (default: miles)
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.plugins import Plugin, PluginError, distance_km, format_distance, parse_time

DAY = timedelta(days=1)
CATCH_UP = timedelta(hours=3)  # started this soon after the hour: send the one that was missed
NEW_NAMED = 5
MAX_NEW = 50_000  # new stations that are counted; the API hands out no more


class DigestPlugin(Plugin):
    name = "digest"
    title = "Daily digest"
    description = "A summary of the last 24 hours, once a day, on the bell and in your Telegram chat."
    internet = ""  # none: it reads the app's own log (the Telegram bridge does the posting)

    async def start(self) -> None:
        at = re.match(r"^(\d{1,2}):(\d{2})$", self.ctx.setting("at", "08:00"))
        if at is None or int(at[1]) > 23 or int(at[2]) > 59:
            raise PluginError("DIGEST_AT must be a time such as 08:00")
        self.hour, self.minute = int(at[1]), int(at[2])
        zone = self.ctx.setting("tz") or os.environ.get("TZ", "") or "UTC"
        try:
            self.tz = ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise PluginError(f"DIGEST_TZ: {zone} is not a time zone (try America/New_York)") from exc
        self.zone = zone
        self.units = "km" if self.ctx.setting("units").lower() == "km" else "mi"
        self.next: datetime | None = None
        self.last_sent: datetime | None = None
        self.last_text = ""
        self.sent = 0

    def due_after(self, now: datetime) -> datetime:
        """The first DIGEST_AT after ``now``, in the digest's time zone."""
        local = now.astimezone(self.tz)
        due = local.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        if due <= local:
            day = (local + DAY).date()
            due = datetime(day.year, day.month, day.day, self.hour, self.minute, tzinfo=self.tz)
        return due

    async def run(self) -> None:
        now = datetime.now(UTC)
        missed = self.due_after(now - DAY)  # today's, if its time has passed
        if missed <= now < missed + CATCH_UP and not await self._sent_since(now - timedelta(hours=20)):
            await self.send()
        while True:
            self.next = self.due_after(datetime.now(UTC))
            # Short naps instead of one long sleep: the clock may be set meanwhile.
            while (wait := (self.next - datetime.now(UTC)).total_seconds()) > 0:  # noqa: ASYNC110
                await asyncio.sleep(min(wait, 60))
            await self.send()

    async def _sent_since(self, since: datetime) -> bool:
        """Was a digest sent since then?  The store has the time of the last one.  When that
        does not say so, the digest's own alerts are asked as well: they are all there is on
        the first run after an update, but the operator can clear them."""
        try:
            kept = await self.ctx.store.get("last_sent")
        except Exception:  # whatever is wrong with what is stored: the alerts are asked
            self.log.exception("Could not read when the last digest was sent; going by the alerts")
            kept = None
        last = parse_time(kept) if isinstance(kept, str) else None
        if kept is not None and last is None:
            self.log.warning("What is stored as the time of the last digest is no time; going by the alerts")
        if last is not None and last >= since:
            return True
        return bool((await self.ctx.alert_counts(since)).get(self.name))

    async def send(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        text, short = await self.compose(now)
        await self.ctx.alert(self.ctx.mycall, short, detail=text)
        self.last_sent, self.last_text, self.sent = now, short, self.sent + 1
        try:
            await self.ctx.store.set("last_sent", now.isoformat())
        except Exception:  # it was sent all the same
            self.log.exception("Could not save when the digest was sent")

    async def _farthest(self, calls: Collection[str]) -> tuple[float, str] | None:
        """How far the farthest of these stations is from this station's own position, in km,
        and which one it is.  None when this station has no position set, or none of them has
        one."""
        home = self.ctx.my_position()
        if home is None or not calls:
            return None
        spots = await self.ctx.positions(calls)
        return max(((distance_km(*home, *at), call) for call, at in spots.items()), default=None)

    async def compose(self, now: datetime) -> tuple[str, str]:
        """The digest for the 24 hours before ``now``: the full text, and one line of it."""
        since, before = now - DAY, now - 2 * DAY
        today = await self.ctx.packet_counts(since, now)
        total, stations, sent = today.packets, today.stations, today.sent
        day_before = (await self.ctx.packet_counts(before, since)).packets
        oldest = (await self.ctx.log_range()).oldest
        new = await self.ctx.new_stations(since, now, limit=MAX_NEW)
        messages = await self.ctx.message_counts(since, now)
        alerts = await self.ctx.alert_counts(since, now)
        alerts.pop(self.name, None)  # the digests themselves

        names = {c.id: c.name for c in self.ctx.connections()}

        best: tuple[str, float, str] | None = None  # callsign, km, connection name
        for conn, name in self.ctx.radios().items():
            far = await self._farthest((await self.ctx.heard_between(conn, since, now)).direct)
            if far and (best is None or far[0] > best[1]):
                best = (far[1], far[0], name)

        trouble = [w.split(". ")[0].rstrip(".") for w in self.ctx.warnings()]
        trouble += [
            f"{c.name} is not connected" for c in self.ctx.connections() if c.enabled and not c.connected
        ]

        local = now.astimezone(self.tz)
        lines = [f"📊 {self.ctx.mycall} daily digest · {local:%a %b %-d}"]
        change = ""
        if oldest is not None and day_before and oldest <= before + timedelta(hours=1):
            change = f" ({100 * (total - day_before) / day_before:+.0f}% on the day before)"
        lines.append(f"Heard {total:,} packets from {stations:,} stations{change}")
        if today.by_connection:  # in the operator's order; a connection that is gone comes last
            lines.append(
                " · ".join(
                    f"{names.get(via, via or '?')} {c.packets:,} ({c.stations:,} stations)"
                    for via, c in today.by_connection.items()
                )
            )
        if new:
            more = f" and {len(new) - NEW_NAMED} more" if len(new) > NEW_NAMED else ""
            lines.append(f"New stations: {len(new)} ({', '.join(new[:NEW_NAMED])}{more})")
        else:
            lines.append("New stations: none")
        if best:
            lines.append(
                f"Farthest heard directly: {best[0]}, {format_distance(best[1], self.units)} on {best[2]}"
            )
        got, out = messages.received, messages.sent
        never = f" ({messages.unacknowledged} never acknowledged)" if messages.unacknowledged else ""
        lines.append(f"Messages: {got} received, {out} sent{never}")
        lines.append(f"Transmitted {sent:,} packets")
        if alerts:
            lines.append("Alerts: " + ", ".join(f"{count} {kind}" for kind, count in alerts.items()))
        lines.append("Trouble now: " + "; ".join(trouble) if trouble else "No trouble showing now.")

        short = f"Daily digest: {total:,} packets from {stations:,} stations in 24 h, {len(new)} new"
        if best:
            short += f", farthest direct {format_distance(best[1], self.units)} ({best[0]})"
        short += f", {got} message{'' if got == 1 else 's'} received"
        if trouble:
            short += f". Trouble: {'; '.join(trouble)}"
        return "\n".join(lines), short[:255]

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {"Sent daily at": f"{self.hour:02d}:{self.minute:02d} ({self.zone})"}
        if self.next is not None:
            out["Next"] = f"{self.next.astimezone(self.tz):%a %b %-d, %H:%M}"
        if self.last_sent is not None:
            out["Last sent"] = f"{self.last_sent.astimezone(self.tz):%a %b %-d, %H:%M}"
            out["It said"] = self.last_text
        out["Digests sent"] = self.sent
        return out
