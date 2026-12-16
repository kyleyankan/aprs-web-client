"""Daily digest: once a day, a summary of the last 24 hours as an alert on the bell, with a
longer version for plugins that pass alerts on (the Telegram bridge posts it in your chat).

What it reports: packets and stations heard, in all and per connection; stations never heard
before; the farthest station a radio heard directly; messages; alerts; and any trouble that is
showing now.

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
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import distinct, func, select

from app.models import Alert, Message, Packet, Station
from app.plugins._heard import distance, farthest, heard_between, radios
from app.plugins.base import Plugin, PluginError

DAY = timedelta(days=1)
CATCH_UP = timedelta(hours=3)  # started this soon after the hour: send the one that was missed
NEW_NAMED = 5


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
        async with self.ctx.station.sm() as s:
            q = select(func.count()).select_from(Alert).where(Alert.kind == self.name, Alert.ts >= since)
            return bool((await s.execute(q)).scalar_one())

    async def send(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        text, short = await self.compose(now)
        await self.ctx.alert(self.ctx.mycall, short, detail=text)
        self.last_sent, self.last_text, self.sent = now, short, self.sent + 1

    async def compose(self, now: datetime) -> tuple[str, str]:
        """The digest for the 24 hours before ``now``: the full text, and one line of it."""
        station = self.ctx.station
        since, before = now - DAY, now - 2 * DAY
        heard_rx = [Packet.direction == "rx", Packet.source != station.mycall]
        today = [*heard_rx, Packet.ts >= since, Packet.ts < now]
        async with station.sm() as s:
            per = (
                await s.execute(
                    select(Packet.via, func.count(), func.count(distinct(Packet.source)))
                    .where(*today)
                    .group_by(Packet.via)
                )
            ).all()
            stations = (
                await s.execute(select(func.count(distinct(Packet.source))).where(*today))
            ).scalar_one()
            day_before = (
                await s.execute(
                    select(func.count())
                    .select_from(Packet)
                    .where(*heard_rx, Packet.ts >= before, Packet.ts < since)
                )
            ).scalar_one()
            oldest = (await s.execute(select(func.min(Packet.ts)))).scalar_one_or_none()
            sent = (
                await s.execute(
                    select(func.count())
                    .select_from(Packet)
                    .where(Packet.direction == "tx", Packet.ts >= since, Packet.ts < now)
                )
            ).scalar_one()
            new = [
                n
                for (n,) in (
                    await s.execute(
                        select(Station.name)
                        .where(
                            Station.first_heard >= since,
                            Station.kind == "station",
                            Station.local.is_not(True),
                        )
                        .order_by(Station.first_heard.desc())
                    )
                ).all()
            ]
            by_direction = (
                await s.execute(
                    select(Message.direction, func.count())
                    .where(Message.ts >= since, Message.ts < now, Message.direction.in_(("in", "out")))
                    .group_by(Message.direction)
                )
            ).all()
            messages: dict[str, int] = {direction: count for direction, count in by_direction}
            unacked = (
                await s.execute(
                    select(func.count())
                    .select_from(Message)
                    .where(Message.ts >= since, Message.direction == "out", Message.status == "failed")
                )
            ).scalar_one()
            alerts = (
                await s.execute(
                    select(Alert.kind, func.count())
                    .where(Alert.ts >= since, Alert.ts < now, Alert.kind != self.name)
                    .group_by(Alert.kind)
                    .order_by(func.count().desc(), Alert.kind)
                )
            ).all()

        names = {t.id: t.name for t in station.cfg.tncs}
        by_conn = sorted(
            per, key=lambda row: [t.id for t in station.cfg.tncs].index(row[0]) if row[0] in names else 99
        )
        total = sum(count for _, count, _ in per)

        best: tuple[str, float, str] | None = None  # callsign, km, connection name
        for conn, name in radios(station).items():
            far = await farthest(station, (await heard_between(station, conn, since, now)).direct)
            if far and (best is None or far[1] > best[1]):
                best = (far[0], far[1], name)

        trouble = [str(w["text"]).split(". ")[0].rstrip(".") for w in station.health]
        trouble += [
            f"{t['name']} is not connected"
            for t in station.tnc_status()
            if t["enabled"] and not t["connected"]
        ]

        local = now.astimezone(self.tz)
        lines = [f"📊 {station.mycall} daily digest · {local:%a %b %-d}"]
        change = ""
        if oldest is not None and day_before:
            oldest = oldest if oldest.tzinfo else oldest.replace(tzinfo=UTC)
            if oldest <= before + timedelta(hours=1):
                change = f" ({100 * (total - day_before) / day_before:+.0f}% on the day before)"
        lines.append(f"Heard {total:,} packets from {stations:,} stations{change}")
        if by_conn:
            lines.append(
                " · ".join(
                    f"{names.get(via, via or '?')} {count:,} ({calls:,} stations)"
                    for via, count, calls in by_conn
                )
            )
        if new:
            more = f" and {len(new) - NEW_NAMED} more" if len(new) > NEW_NAMED else ""
            lines.append(f"New stations: {len(new)} ({', '.join(new[:NEW_NAMED])}{more})")
        else:
            lines.append("New stations: none")
        if best:
            lines.append(f"Farthest heard directly: {best[0]}, {distance(best[1], self.units)} on {best[2]}")
        got, out = int(messages.get("in", 0)), int(messages.get("out", 0))
        never = f" ({unacked} never acknowledged)" if unacked else ""
        lines.append(f"Messages: {got} received, {out} sent{never}")
        lines.append(f"Transmitted {sent:,} packets")
        if alerts:
            lines.append("Alerts: " + ", ".join(f"{count} {kind}" for kind, count in alerts))
        lines.append("Trouble now: " + "; ".join(trouble) if trouble else "No trouble showing now.")

        short = f"Daily digest: {total:,} packets from {stations:,} stations in 24 h, {len(new)} new"
        if best:
            short += f", farthest direct {distance(best[1], self.units)} ({best[0]})"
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
