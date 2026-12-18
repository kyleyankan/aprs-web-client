"""The APRS client engine: decodes what the TNC hears, stores it, tracks
outgoing messages until acked, and beacons our objects and bulletins."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import schemas
from app.core.config import Settings
from app.core.db import utcnow, via_is
from app.models import (
    Alert,
    AppSetting,
    Bulletin,
    LocalObject,
    Message,
    Packet,
    Station,
    TelemetryDef,
    TelemetryReport,
    TrackPoint,
    WeatherReport,
)
from app.services import aprs, ax25, devices, heard, metrics
from app.services.aprsis import AprsIsClient
from app.services.hub import EventHub
from app.services.packet_info import haversine_km, path_hops
from app.services.station_config import KEY_PREFIX, StationConfig, TncConfig
from app.services.stats import airtime_s
from app.services.tnc import KissTncClient, TncNotConnected

log = logging.getLogger(__name__)

DUPLICATE_WINDOW = timedelta(minutes=30)
KILL_REPEATS = 3
KILL_INTERVAL_S = 30
TICK_SECONDS = 2.0
TX_PAUSED_KEY = "tx_paused"
DEDUPE_S = 30.0  # same packet heard on two TNCs within this window counts once

# A radio has "gone quiet" when, over the last QUIET_WINDOW_H hours, it heard no more than
# QUIET_FRACTION of what is usual for it at that time of day.  Only judged when enough packets
# were expected for that to mean something, and once it has been connected long enough to have
# heard them.
QUIET_WINDOW_H = 3.0
QUIET_MIN_WINDOW_H = 0.5
QUIET_FRACTION = 0.1
QUIET_MIN_EXPECTED = 12
QUIET_MIN_DAYS = 2  # earlier days to compare with before "usual" means anything
# Silent: nothing at all for this long, from a radio that heard this many packets earlier in
# the week (one that never hears anything is not news).
SILENT_AFTER_H = 24
SILENT_MIN_BEFORE = 100
# "Nobody repeats you": this many packets sent by radio with a path, none heard coming back.
UNHEARD_WINDOW_H = 6
UNHEARD_MIN_SENT = 6
HEALTH_CHECK_S = 300
HEALTH_ALERT_AGAIN_S = 12 * 3600
HEARD_CHECK_S = 30.0  # how often to look for a new stretch of the packet log to count


class TxDisabled(RuntimeError):
    pass


def dump(schema: type[BaseModel], obj: Any) -> dict[str, Any]:
    return schema.model_validate(obj).model_dump(mode="json")


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _span(hours: float) -> str:
    """A length of time in the unit a person would say it in."""
    if hours >= 48:
        return f"{hours / 24:.0f} days"
    if hours >= 1.5:
        return f"{hours:.0f} hours"
    return f"{hours * 60:.0f} minutes"


def _rowcount(result: Any) -> int:
    """How many rows a DELETE removed (0 where the database does not say)."""
    return max(0, int(getattr(result, "rowcount", 0) or 0))


class AprsStation:
    def __init__(
        self,
        settings: Settings,
        sessionmaker: async_sessionmaker[AsyncSession],
        hub: EventHub,
    ) -> None:
        self.settings = settings
        self.sm = sessionmaker
        self.hub = hub
        self.cfg = StationConfig.from_settings(settings)
        # One client + reader task per enabled TNC connection, keyed by its id.
        self.tncs: dict[str, KissTncClient | AprsIsClient] = {}
        self._tnc_sigs: dict[str, tuple[Any, ...]] = {}
        # Extra APRS-IS filter terms asked for by plugins, by who asked (see set_is_filter_extra).
        self.is_filter_extra: dict[str, str] = {}
        self._connecting = False  # set once connect() has run: filter changes then reconnect
        self._next_status: datetime | None = None
        self._query_replies: dict[tuple[str, str], float] = {}  # rate limiting
        self._bg: set[asyncio.Task[None]] = set()
        self._auto_replies: list[tuple[str, str]] = []
        self._alerted: dict[tuple[str, str], float] = {}  # (station, kind) -> last alert
        self._tnc_tasks: dict[str, asyncio.Task[None]] = {}
        # Recently heard (source, info) -> (monotonic time, tnc id): the same
        # packet heard by two TNCs is processed once.
        self._recent_rx: dict[tuple[str, str], tuple[float, str]] = {}
        self._rx_lock = asyncio.Lock()
        self._sched_task: asyncio.Task[None] | None = None
        self._config_lock = asyncio.Lock()
        self._next_beacon: datetime | None = None
        self.last_beacon: datetime | None = None
        self.started_at = utcnow()
        self._tick_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._last_prune = utcnow() - timedelta(days=1)
        # Things the operator should look at: [{kind, conn, name, text, since}] (see _check_health).
        self.health: list[dict[str, str]] = []
        self._last_health = utcnow() - timedelta(seconds=HEALTH_CHECK_S - 60)
        # The heard log: what each radio hears and misses (see app/services/heard.py).
        self._heard = heard.State()
        self._heard_next = time.monotonic() + 5
        # Counts since the app started, for Prometheus (see app/services/metrics.py).
        self.metrics = metrics.Metrics()
        # Operator kill switch. Starts paused until the stored value is read,
        # so nothing can slip out during startup.
        self.tx_paused = True

    # ------------------------------------------------------------------ life
    async def start(self) -> None:
        await self.load()
        await self.connect()

    async def load(self) -> None:
        """Read the saved settings.  Nothing is connected or sent yet."""
        async with self.sm() as s:
            row = await s.get(AppSetting, TX_PAUSED_KEY)
            self.tx_paused = row is not None and row.value == "1"
            res = await s.execute(select(AppSetting).where(AppSetting.key.startswith(KEY_PREFIX)))
            self.cfg = self.cfg.merged({r.key: r.value for r in res.scalars()})

    async def connect(self) -> None:
        """Open the connections and start the timed work (beacons, retries, housekeeping)."""
        if self.cfg.beacon_enabled:
            self._next_beacon = utcnow()
        if self.cfg.status_enabled and self.cfg.status_text:
            self._next_status = utcnow() + timedelta(seconds=20)
        self._connecting = True
        await self._sync_tncs()
        self._sched_task = asyncio.create_task(self._scheduler(), name="scheduler")

    async def stop(self) -> None:
        for tnc_id in list(self.tncs):
            await self._stop_tnc(tnc_id)
        if self._sched_task is not None:
            self._sched_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sched_task

    def _is_filter(self, t: TncConfig) -> str:
        """APRS-IS server filter. A plain number is a radius in km around our
        beacon location, empty means 50 km, anything else is sent as written."""
        f = t.filter.strip()
        # Terms plugins asked for are added to whatever is in force: on APRS-IS a packet
        # passes when any one term matches, so adding terms only ever lets more through.
        extra = " ".join(v for _, v in sorted(self.is_filter_extra.items()) if v)
        if f and not f.isdigit():
            return f"{f} {extra}".strip()
        # b/CALL: also our own packets as iGates pass them on ("who hears me").
        mine = f"b/{self.mycall}" if self.tx_configured else ""
        if self.cfg.beacon_lat is not None and self.cfg.beacon_lon is not None:
            mine = f"r/{self.cfg.beacon_lat:.3f}/{self.cfg.beacon_lon:.3f}/{f or 50} {mine}".strip()
        return f"{mine} {extra}".strip()

    async def set_is_filter_extra(self, owner: str, terms: str) -> None:
        """Add APRS-IS filter terms on ``owner``'s behalf (empty takes them away).  The
        APRS-IS connections log in again when that changes what they ask for."""
        terms = " ".join(terms.split())
        if self.is_filter_extra.get(owner, "") == terms:
            return
        if terms:
            self.is_filter_extra[owner] = terms
        else:
            self.is_filter_extra.pop(owner, None)
        if self._connecting:
            async with self._config_lock:
                await self._sync_tncs()
            await self.hub.broadcast("status", self.status())

    async def raise_alert(self, kind: str, station: str, text: str, detail: str = "") -> dict[str, Any]:
        """Put an alert on the bell (and tell the plugins).  ``station`` is what a click on
        the alert opens.  ``detail`` is a longer version for plugins that pass alerts on: it
        rides along in the event and is not kept."""
        async with self.sm() as s:
            alert = Alert(ts=utcnow(), kind=kind[:12], station=station[:16], text=text[:255], read=False)
            s.add(alert)
            await s.commit()
            data = dump(schemas.AlertOut, alert)
        if detail:
            data["detail"] = detail
        await self.hub.broadcast("alert", data)
        return data

    def _tnc_signature(self, t: TncConfig) -> tuple[Any, ...]:
        """What a running client was built from; a change means reconnect."""
        if t.kind == "aprsis":
            return ("aprsis", t.host, t.port, self.mycall, t.passcode, self._is_filter(t))
        return ("kiss", *t.address)

    def _make_tnc(self, t: TncConfig) -> KissTncClient | AprsIsClient:
        if t.kind == "aprsis":

            async def on_packet(source: str, dest: str, path: list[str], info: str) -> None:
                await self.handle_packet(source, dest, path, info, t.id)

            return AprsIsClient(
                t.host,
                t.port,
                self.mycall,
                t.passcode,
                self._is_filter(t),
                on_packet,
                self._on_tnc_status,
            )

        async def on_frame(raw: bytes) -> None:
            await self.handle_frame(raw, t.id)

        return KissTncClient(
            t.host,
            t.port,
            on_frame,
            self._on_tnc_status,
            kiss_port=t.kiss_port,
            reconnect_seconds=self.settings.tnc_reconnect_seconds,
        )

    async def _stop_tnc(self, tnc_id: str) -> None:
        self._tnc_sigs.pop(tnc_id, None)
        client, task = self.tncs.pop(tnc_id, None), self._tnc_tasks.pop(tnc_id, None)
        if client is not None:
            await client.stop()
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _sync_tncs(self, old: StationConfig | None = None) -> None:
        """Start/stop/reconnect TNC clients to match ``self.cfg.tncs``."""
        wanted = {t.id: t for t in self.cfg.tncs if t.enabled}
        for tnc_id in list(self.tncs):
            if tnc_id not in wanted or self._tnc_sigs.get(tnc_id) != self._tnc_signature(wanted[tnc_id]):
                log.warning("Stopping connection %s", tnc_id)
                await self._stop_tnc(tnc_id)
        for tnc_id, t in wanted.items():
            if tnc_id not in self.tncs:
                log.info("Starting %s connection %s (%s:%s)", t.kind, t.name, t.host, t.port)
                self._tnc_sigs[tnc_id] = self._tnc_signature(t)
                self.tncs[tnc_id] = client = self._make_tnc(t)
                self._tnc_tasks[tnc_id] = asyncio.create_task(client.run(), name=f"tnc-{tnc_id}")

    def tnc_status(self) -> list[dict[str, Any]]:
        out = []
        for t in self.cfg.tncs:
            c = self.tncs.get(t.id)
            out.append(
                t.model_dump(exclude={"passcode"})
                | {
                    "can_transmit": bool(c and c.can_transmit and t.transmit),
                    "effective_filter": self._is_filter(t) if t.kind == "aprsis" else None,
                    "connected": bool(c and c.connected),
                    "server": getattr(c, "server", None) if c and c.connected else None,
                    "error": c.last_error if c else None,
                    "connected_since": c.connected_since if c else None,
                    "connects": c.connect_count if c else 0,
                    "frames_in": c.frames_in if c else 0,
                    "frames_out": c.frames_out if c else 0,
                    "quiet": next((w["text"] for w in self.health if w["conn"] == t.id), None),
                }
            )
        return out

    @property
    def mycall(self) -> str:
        return self.cfg.mycall

    @property
    def tx_configured(self) -> bool:
        return self.cfg.tx_configured

    def is_blocked(self, call: str) -> bool:
        """Is this sender on the block list?  (This station itself never is.)"""
        c = self.cfg
        return bool(c.block_calls) and call.upper() != self.mycall and c.matches(c.block_calls, call)

    def is_muted(self, call: str) -> bool:
        """Is this sender kept quiet: muted, or blocked outright?"""
        c = self.cfg
        return self.is_blocked(call) or (
            bool(c.mute_calls) and call.upper() != self.mycall and c.matches(c.mute_calls, call)
        )

    async def set_quiet(self, call: str, how: str) -> StationConfig:
        """Put a callsign or pattern on the mute list ("mute") or the block list ("block"), or
        take it off both ("none").  Raises ValueError for a pattern the lists don't accept."""
        call = call.strip().upper()
        mute = [p for p in self.cfg.mute_calls.splitlines() if p and p != call]
        block = [p for p in self.cfg.block_calls.splitlines() if p and p != call]
        if how == "mute":
            mute.append(call)
        elif how == "block":
            block.append(call)
        changed = {"mute_calls": "\n".join(mute), "block_calls": "\n".join(block)}
        return await self.update_config(StationConfig.model_validate({**self.cfg.model_dump(), **changed}))

    async def _quieten(self) -> None:
        """Mark what muted and blocked senders already sent as read: no badge is left behind."""
        async with self.sm() as s:
            unread = select(Message).where(Message.direction == "in", Message.read.is_(False))
            changed = [m for m in (await s.execute(unread)).scalars() if self.is_muted(m.source)]
            for m in changed:
                m.read = True
            await s.commit()
            events = [dump(schemas.MessageOut, m) for m in changed]
        for data in events:
            await self.hub.broadcast("message", data)

    async def update_config(self, new: StationConfig) -> StationConfig:
        """Save new settings and apply them live (reconnecting the TNC if needed)."""
        async with self._config_lock:
            old = self.cfg
            async with self.sm() as s:
                for key, value in new.to_rows().items():
                    row = await s.get(AppSetting, key)
                    if row is None:
                        s.add(AppSetting(key=key, value=value))
                    else:
                        row.value = value
                await s.commit()
            self.cfg = new
            if self._sched_task is not None:  # started
                await self._sync_tncs(old)
            beacon_keys = [k for k in StationConfig.model_fields if k.startswith("beacon_") or k == "mycall"]
            if not new.beacon_enabled:
                self._next_beacon = None
            elif any(getattr(old, k) != getattr(new, k) for k in beacon_keys) or self._next_beacon is None:
                self._next_beacon = utcnow()  # changed: announce the new position now
            if old.mycall != new.mycall:
                log.warning("Callsign changed from %s to %s", old.mycall, new.mycall)
                # The old callsign is no longer this station: if it is heard again it is someone
                # else's (another radio of the same operator, say), not ours.
                async with self.sm() as s:
                    await s.execute(
                        update(Station)
                        .where(Station.name == old.mycall, Station.kind == "station")
                        .values(local=False)
                    )
                    await s.commit()
            if not (new.status_enabled and new.status_text):
                self._next_status = None
            elif (old.status_enabled, old.status_text) != (
                new.status_enabled,
                new.status_text,
            ) or self._next_status is None:
                self._next_status = utcnow()
        if (old.mute_calls, old.block_calls) != (new.mute_calls, new.block_calls):
            await self._quieten()
        await self.hub.broadcast("status", self.status())
        # Send a due beacon before returning so the response (and the page) is current.
        await self.tick()
        await self.hub.broadcast("config", self.config_state())
        return new

    def config_state(self) -> dict[str, Any]:
        return {
            **self.cfg.model_dump(),
            "tx_configured": self.tx_configured,
            "last_beacon": self.last_beacon.isoformat() if self.last_beacon else None,
            "next_beacon": self._next_beacon.isoformat() if self._next_beacon else None,
            "next_status": self._next_status.isoformat() if self._next_status else None,
            "aprs_tocall": self.settings.aprs_tocall,
        }

    async def beacon_now(self, trial: StationConfig | None = None) -> str:
        """Send one position beacon now and return the info field sent.

        ``trial`` lets the Settings page test unsaved beacon values (location,
        symbol, comment, path) without saving them. Returns the info sent."""
        self._require_tx()
        cfg = trial or self.cfg
        if cfg.beacon_lat is None or cfg.beacon_lon is None:
            raise TxDisabled("set your beacon location in Settings first")
        async with self._tick_lock:  # never race the scheduler's own beacon
            info = await self._send_beacon(utcnow(), cfg)
            if trial is None and self.cfg.beacon_enabled:
                self._next_beacon = utcnow() + timedelta(seconds=self.cfg.beacon_interval_s)
        await self.hub.broadcast("config", self.config_state())
        return info

    @staticmethod
    def beacon_info(c: StationConfig) -> str:
        assert c.beacon_lat is not None and c.beacon_lon is not None
        # '=' : position without timestamp, station can receive messages
        comment = c.beacon_comment
        if c.beacon_phg:
            # PHG is a data extension: it goes straight after the symbol and
            # shares the 43-character comment field.
            phg = aprs.phg_encode(c.beacon_power_w, c.beacon_height_ft, c.beacon_gain_db, c.beacon_dir_deg)
            comment = phg + comment[:36]
        return (
            f"={aprs.format_lat(c.beacon_lat)}{c.beacon_symbol_table}"
            f"{aprs.format_lon(c.beacon_lon)}{c.beacon_symbol_code}{comment}"
        )

    async def _send_beacon(self, now: datetime, cfg: StationConfig | None = None) -> str:
        c = cfg or self.cfg
        info = self.beacon_info(c)
        async with self.sm() as s:
            await self.transmit(info, s, c.beacon_path, c.beacon_tx_on or None)
            st = await self._upsert_station(s, self.mycall, "station", self.mycall, now)
            st.local = True
            assert c.beacon_lat is not None and c.beacon_lon is not None
            await self._track_own(s, st, c.beacon_lat, c.beacon_lon, now)
            st.lat, st.lon = c.beacon_lat, c.beacon_lon
            st.symbol_table, st.symbol_code = c.beacon_symbol_table, c.beacon_symbol_code
            st.comment = c.beacon_comment
            st.path = c.beacon_path
            st.device = devices.identify(self.settings.aprs_tocall)
            st.alive = True
            await s.flush()
            data = dump(schemas.StationOut, st)
            await s.commit()
        self.last_beacon = now
        await self.hub.broadcast("station", data)
        return info

    async def _tick_beacon(self, now: datetime) -> None:
        if not self.cfg.beacon_enabled or self._next_beacon is None or self._next_beacon > now:
            return
        try:
            await self._send_beacon(now)
        except (TncNotConnected, TxDisabled):
            self._next_beacon = now + timedelta(seconds=10)
            return
        self._next_beacon = now + timedelta(seconds=self.cfg.beacon_interval_s)
        await self.hub.broadcast("config", self.config_state())

    async def _tick_status(self, now: datetime) -> None:
        c = self.cfg
        if not (c.status_enabled and c.status_text) or self._next_status is None or self._next_status > now:
            return
        try:
            await self.transmit(">" + c.status_text, None, c.beacon_path, c.beacon_tx_on or None)
        except (TncNotConnected, TxDisabled):
            self._next_status = now + timedelta(seconds=10)
            return
        self._next_status = now + timedelta(seconds=c.status_interval_s)

    def status(self) -> dict[str, Any]:
        tncs = self.tnc_status()
        enabled = [t for t in tncs if t["enabled"]]
        up = [t for t in enabled if t["connected"]]
        candidates = up or enabled or tncs
        first = candidates[0] if candidates else None
        return {
            "mycall": self.mycall,
            "tx_enabled": self.tx_configured and not self.tx_paused,
            "tx_configured": self.tx_configured,
            "tx_paused": self.tx_paused,
            # Summary for the header; per-connection details in "tncs".
            "tnc_host": first["host"] if first else "",
            "tnc_port": first["port"] if first else 0,
            "tnc_connected": bool(up),
            "tnc_error": next((t["error"] for t in enabled if t["error"]), None),
            "tncs_up": len(up),
            "tncs_enabled": len(enabled),
            "tncs": tncs,
            "path": self.cfg.aprs_path,
            "warnings": self.health,
        }

    async def _on_tnc_status(self, up: bool) -> None:
        await self.hub.broadcast("status", self.status())
        if up:
            self._wake.set()  # flush anything that queued while offline

    # ------------------------------------------------------------- receive
    def _is_cross_tnc_duplicate(self, pkt: aprs.AprsPacket, tnc_id: str) -> str | None:
        """If another TNC heard this exact packet in the last 30 s, return its id."""
        mono = time.monotonic()
        if len(self._recent_rx) > 2000:
            self._recent_rx = {k: v for k, v in self._recent_rx.items() if mono - v[0] < DEDUPE_S}
        key = (pkt.source, pkt.info)
        seen = self._recent_rx.get(key)
        if seen is not None and mono - seen[0] < DEDUPE_S and seen[1] != tnc_id:
            return seen[1]
        self._recent_rx[key] = (mono, tnc_id)
        return None

    def _tnc_name(self, tnc_id: str) -> str:
        t = self.cfg.tnc(tnc_id)
        return t.name if t else tnc_id

    async def handle_frame(self, raw: bytes, tnc_id: str = "tnc1") -> None:
        """A raw AX.25 frame from a KISS TNC."""
        try:
            frame = ax25.decode_frame(raw)
        except ax25.Ax25Error as exc:
            log.debug("Undecodable AX.25 frame: %s", exc)
            return
        if not frame.is_ui:
            return
        await self.handle_packet(
            str(frame.source), str(frame.dest), frame.path(), aprs.decode_info(frame.info), tnc_id
        )

    async def handle_packet(self, source: str, dest: str, path: list[str], info: str, tnc_id: str) -> None:
        """One received APRS packet from any connection (KISS or APRS-IS)."""
        now = utcnow()
        # A zero byte cannot be stored as text; without this the whole packet would be lost.
        source, dest, info = aprs.clean_text(source), aprs.clean_text(dest), aprs.clean_text(info)
        path = [aprs.clean_text(p) for p in path]
        pkt = aprs.parse(source, dest, path, info)
        events: list[tuple[str, dict[str, Any]]] = []
        acks: list[tuple[str, str]] = []
        queries: list[tuple[str, str, bool]] = []
        # One packet at a time. Two connections can deliver the same packet within a millisecond;
        # handled side by side, the second would look for a station the first has not saved yet.
        async with self._rx_lock:
            self._auto_replies = []
            dup_of = self._is_cross_tnc_duplicate(pkt, tnc_id)
            self.metrics.packet_received(
                tnc_id,
                pkt.type,
                duplicate=dup_of is not None,
                invalid=bool(pkt.error),
                air_s=self._air_s(tnc_id, len(pkt.path), len(pkt.info)),
            )
            async with self.sm() as s:
                row = Packet(
                    ts=now,
                    direction="rx",
                    source=pkt.source[:16],
                    dest=pkt.dest[:16],
                    path=",".join(pkt.path)[:128],
                    info=pkt.info,
                    ptype=pkt.type,
                    error=(pkt.error or None) and pkt.error[:255],
                    tnc=self._tnc_name(tnc_id)[:32],
                    via=tnc_id,
                    duplicate=dup_of is not None,
                )
                s.add(row)
                if dup_of is None:  # logged either way, but only acted on once
                    await self._apply(s, pkt, now, events, acks, queries, tnc_id)
                else:
                    await self._note_also_heard(s, pkt, now, tnc_id, events)
                await s.commit()
                events.insert(0, ("packet", dump(schemas.PacketOut, row)))
            auto_replies = list(self._auto_replies)  # ours; the next packet starts a new list
        for event, data in events:
            await self.hub.broadcast(event, data)
        for to, msgno in acks:
            try:
                await self._reply(aprs.encode_ack(to, msgno), tnc_id)
            except (TncNotConnected, TxDisabled) as exc:
                log.warning("Could not ack %s:%s: %s", to, msgno, exc)
        for to, text in auto_replies:
            await self._send_oneshot(to, text, tnc_id)
        heard = f"{pkt.source}>{pkt.dest}" + (f",{','.join(pkt.path)}" if pkt.path else "")
        for who, query, directed in queries:
            await self._answer_query(who, query, heard, directed)

    async def _reply(self, info: str, heard_on: str) -> str:
        """Answer on the connection the other station reached us on; if that
        one can't transmit (e.g. receive-only APRS-IS), use the others."""
        try:
            return await self.transmit(info, None, None, heard_on)
        except TncNotConnected:
            return await self.transmit(info)

    async def _send_oneshot(self, to: str, text: str, heard_on: str) -> None:
        """Send a message once, with no ack or retries (auto-replies), and show it in the thread."""
        try:
            via = await self._reply(aprs.encode_message(to, text), heard_on)
        except (TncNotConnected, TxDisabled) as exc:
            log.warning("Could not send auto-reply to %s: %s", to, exc)
            return
        async with self.sm() as s:
            msg = Message(
                ts=utcnow(), direction="out", source=self.mycall, addressee=to[:16], peer=to[:16],
                text=text[:255], status="sent", tries=1, read=True, via=via,
            )  # fmt: skip
            s.add(msg)
            await s.commit()
        await self.hub.broadcast("message", dump(schemas.MessageOut, msg))

    @staticmethod
    def _add_via(existing: str | None, via: str) -> str:
        ids = [v for v in (existing or "").split(",") if v]
        return ",".join(ids if via in ids else [*ids, via])[:128]

    @staticmethod
    def _mark_heard(st: Station, via: str, now: datetime) -> None:
        # Reassign (not mutate) so SQLAlchemy sees the JSON change.
        st.heard_on = {**(st.heard_on or {}), via: now.isoformat()}

    async def _note_also_heard(
        self,
        s: AsyncSession,
        pkt: aprs.AprsPacket,
        now: datetime,
        via: str,
        events: list[tuple[str, dict[str, Any]]],
    ) -> None:
        """A second connection heard a packet we already handled: record that
        it reaches us there too, without acting on it again."""
        name = pkt.name if pkt.type in ("object", "item") and pkt.name else pkt.source
        st = await self._get_station(s, name[:16])
        if st is not None:
            self._mark_heard(st, via, now)
            await s.flush()
            events.append(("station", dump(schemas.StationOut, st)))
        if pkt.type == "message" and pkt.addressee and pkt.text is not None:
            q = select(Message).where(
                Message.source == pkt.source[:16],
                Message.addressee == pkt.addressee[:16],
                Message.text == pkt.text[:255],
                Message.ts > now - DUPLICATE_WINDOW,
            )
            for m in (await s.execute(q)).scalars():
                m.via = self._add_via(m.via, via)
                events.append(("message", dump(schemas.MessageOut, m)))
        elif pkt.type == "bulletin" and pkt.bulletin_id:
            q2 = select(Bulletin).where(
                Bulletin.local.is_(False),
                Bulletin.source == pkt.source[:16],
                Bulletin.bln_id == pkt.bulletin_id,
                Bulletin.group == (pkt.bulletin_group or "")[:5],
            )
            for b in (await s.execute(q2)).scalars():
                b.via = self._add_via(b.via, via)
                events.append(("bulletin", dump(schemas.BulletinOut, b)))

    # --------------------------------------------------------------- queries
    def _query_allowed(self, key: tuple[str, str], min_gap_s: float) -> bool:
        mono = time.monotonic()
        if mono - self._query_replies.get(key, -1e9) < min_gap_s:
            return False
        if len(self._query_replies) > 500:
            self._query_replies.clear()
        self._query_replies[key] = mono
        return True

    async def _answer_query(self, who: str, query: str, heard: str, directed: bool) -> None:
        """Reply to an APRS query. Directed ones come as messages to us
        (?APRSP, ?APRSS, ?APRST / ?PING?, ?APRSD); ?APRS? is a general query."""
        c = self.cfg
        q = query.strip().strip("?").upper().split(" ")[0] if query.strip("? ") else ""
        if not (c.answer_queries and self.tx_configured and not self.tx_paused) or not q:
            return
        if who.upper() == self.mycall:
            return
        if not self._query_allowed((who if directed else "*", q), 60 if directed else 300):
            log.info("Query %s from %s ignored (rate limit)", q, who)
            return
        log.info("Answering %s query ?%s from %s", "directed" if directed else "general", q, who)
        try:
            if q in ("APRSP", "APRS"):
                if c.beacon_lat is None or c.beacon_lon is None:
                    return
                if directed:
                    async with self._tick_lock:
                        await self._send_beacon(utcnow())
                else:
                    # Everyone answers a general query: spread the replies out.
                    async def later() -> None:
                        await asyncio.sleep(random.uniform(3, 30))
                        try:
                            async with self._tick_lock:
                                await self._send_beacon(utcnow())
                        except (TncNotConnected, TxDisabled):
                            pass

                    task = asyncio.create_task(later(), name="query-reply")
                    self._bg.add(task)
                    task.add_done_callback(self._bg.discard)
            elif q == "APRSS" and c.status_text:
                await self.transmit(">" + c.status_text, None, c.beacon_path)
            elif q in ("APRST", "PING") and directed:
                await self.transmit(aprs.encode_message(who, f"Path - {heard}"[:67]))
            elif q == "APRSD" and directed:
                await self.transmit(aprs.encode_message(who, await self._directs_text()))
        except (TncNotConnected, TxDisabled) as exc:
            log.warning("Could not answer query from %s: %s", who, exc)

    async def _directs_text(self) -> str:
        """``Directs= CALL CALL ...``: stations heard without a digipeater in the last hour."""
        async with self.sm() as s:
            res = await s.execute(
                select(Packet.source, Packet.path)
                .where(Packet.direction == "rx", Packet.ts >= utcnow() - timedelta(hours=1))
                .order_by(Packet.id.desc())
                .limit(2000)
            )
            calls: list[str] = []
            for source, path in res.tuples():
                if (
                    source not in calls
                    and source != self.mycall
                    and not any(h["used"] for h in path_hops(path))
                ):
                    calls.append(source)
        text = "Directs="
        for call in calls:
            if len(text) + 1 + len(call) > 67:
                break
            text += " " + call
        return text

    async def _apply(
        self,
        s: AsyncSession,
        pkt: aprs.AprsPacket,
        now: datetime,
        events: list[tuple[str, dict[str, Any]]],
        acks: list[tuple[str, str]],
        queries: list[tuple[str, str, bool]],
        via: str,
    ) -> None:
        if pkt.type in ("position", "object", "item") and pkt.position:
            name = pkt.name if pkt.type in ("object", "item") and pkt.name else pkt.source
            kind = pkt.type if pkt.type != "position" else "station"
            st = await self._upsert_station(s, name, kind, pkt.source, now)
            await self._apply_position(s, st, pkt.position, now)
            st.comment = pkt.comment[:255]
            st.area = pkt.area
            st.alive = pkt.alive
            st.path = ",".join(pkt.path)[:128]
            st.device = devices.identify(pkt.dest, pkt.extra)
            self._mark_heard(st, via, now)
            if pkt.weather:
                await self._store_weather(s, st, pkt.weather, now)
            await s.flush()
            events.append(("station", dump(schemas.StationOut, st)))
            await self._check_alerts(s, st, pkt, now, events)
        elif pkt.type == "weather" and pkt.weather:
            st = await self._upsert_station(s, pkt.source, "station", pkt.source, now)
            if st.lat is None:
                st.symbol_table, st.symbol_code = "/", "_"
            self._mark_heard(st, via, now)
            await self._store_weather(s, st, pkt.weather, now)
            await s.flush()
            events.append(("station", dump(schemas.StationOut, st)))
        elif pkt.type == "telemetry" and pkt.telemetry:
            st = await self._upsert_station(s, pkt.source, "station", pkt.source, now)
            self._mark_heard(st, via, now)
            await s.flush()
            t = pkt.telemetry
            st.telemetry = {"ts": now.isoformat(), "seq": t["seq"], "analog": t["analog"], "bits": t["bits"]}
            s.add(TelemetryReport(station_id=st.id, ts=now, seq=t["seq"], analog=t["analog"], bits=t["bits"]))
            await s.flush()
            events.append(("station", dump(schemas.StationOut, st)))
        elif pkt.type == "telemetry-def" and pkt.telemetry and pkt.addressee:
            await self._store_telemetry_def(s, pkt.addressee.upper()[:16], pkt.telemetry)
        elif pkt.type == "query" and pkt.text:
            if not self.is_blocked(pkt.source):
                queries.append((pkt.source, pkt.text, False))
        elif pkt.type == "status" and pkt.status is not None:
            st = await self._upsert_station(s, pkt.source, "station", pkt.source, now)
            st.status = pkt.status[:255]
            st.device = st.device or devices.identify(pkt.dest, pkt.extra)
            self._mark_heard(st, via, now)
            await s.flush()
            events.append(("station", dump(schemas.StationOut, st)))
        elif pkt.type == "message" and pkt.addressee and pkt.text is not None:
            await self._on_message(s, pkt, now, events, acks, queries, via)
        elif pkt.type in ("ack", "rej") and pkt.addressee and pkt.msgno:
            if pkt.addressee.upper() == self.mycall:
                await self._on_ack(s, pkt.source, pkt.msgno, pkt.type == "rej", events)
        elif pkt.type == "bulletin" and pkt.bulletin_id and pkt.text:
            await self._on_bulletin(s, pkt, now, events, via)
        if pkt.type not in ("position", "object", "item", "weather", "telemetry", "status"):
            # Anything else still means we heard that station.
            existing = await self._get_station(s, pkt.source[:16])
            if existing is not None and pkt.source.upper() != self.mycall:
                existing.last_heard = now
                existing.packet_count += 1
                self._mark_heard(existing, via, now)

    async def _check_alerts(
        self,
        s: AsyncSession,
        st: Station,
        pkt: aprs.AprsPacket,
        now: datetime,
        events: list[tuple[str, dict[str, Any]]],
    ) -> None:
        """Raise an alert for a watched station, one coming within range, or an emergency."""
        c = self.cfg
        if st.local or st.name.upper() == self.mycall or pkt.source.upper() == self.mycall:
            return
        found: list[tuple[str, str, float]] = []  # kind, text, cooldown seconds
        if pkt.extra.get("mice_status") == "Emergency" and c.alert_emergency:
            found.append(("emergency", f"{st.name} is reporting an EMERGENCY (Mic-E)", 600))
        quiet = self.is_muted(st.name) or self.is_blocked(st.name) or self.is_blocked(pkt.source)
        if quiet:
            pass  # a muted or blocked station raises nothing but an emergency
        elif c.watch_calls and c.matches(c.watch_calls, st.name, pkt.source):
            found.append(("watch", f"{st.name} heard (on your watch list)", 1800))
        in_view = st.lat is not None and st.lon is not None and c.beacon_lat is not None
        if not quiet and c.alert_range_km and in_view:
            assert st.lat is not None and st.lon is not None and c.beacon_lat is not None
            assert c.beacon_lon is not None
            km = haversine_km(c.beacon_lat, c.beacon_lon, st.lat, st.lon)
            if km <= c.alert_range_km and not c.matches(c.hide_patterns, st.name, st.source):
                found.append(("range", f"{st.name} is {km:.1f} km away (within {c.alert_range_km} km)", 3600))
        mono = time.monotonic()
        for kind, text, cooldown in found:
            if mono - self._alerted.get((st.name, kind), -1e9) < cooldown:
                continue
            self._alerted[(st.name, kind)] = mono
            alert = Alert(ts=now, kind=kind, station=st.name[:16], text=text[:255], read=False)
            s.add(alert)
            await s.flush()
            events.append(("alert", dump(schemas.AlertOut, alert)))

    async def _store_weather(self, s: AsyncSession, st: Station, wx: dict[str, float], now: datetime) -> None:
        st.weather = {**wx, "ts": now.isoformat()}
        if st.id is None:
            await s.flush()
        s.add(WeatherReport(station_id=st.id, ts=now, data=wx))

    async def _store_telemetry_def(self, s: AsyncSession, station: str, d: dict[str, Any]) -> None:
        row = await s.get(TelemetryDef, station)
        if row is None:
            row = TelemetryDef(station=station)
            s.add(row)
        values: list[str] = d["values"]
        if d["def"] == "PARM":
            row.parm = [v[:20] for v in values[:13]]
        elif d["def"] == "UNIT":
            row.unit = [v[:20] for v in values[:13]]
        elif d["def"] == "EQNS":
            row.eqns = [aprs.finite(v) for v in values[:15]]
        elif d["def"] == "BITS":
            row.bits = "".join(c for c in values[0] if c in "01")[:8] if values else None
            row.title = ",".join(values[1:])[:64] or None

    async def _get_station(self, s: AsyncSession, name: str) -> Station | None:
        res = await s.execute(select(Station).where(Station.name == name))
        return res.scalar_one_or_none()

    async def _upsert_station(
        self, s: AsyncSession, name: str, kind: str, source: str, now: datetime
    ) -> Station:
        st = await self._get_station(s, name[:16])
        if st is None:
            st = Station(
                name=name[:16],
                kind=kind,
                source=source[:16],
                first_heard=now,
                last_heard=now,
                packet_count=0,
                comment="",
                status="",
                path="",
                alive=True,
                local=False,
            )
            s.add(st)
        st.kind = kind
        st.source = source[:16]
        st.last_heard = now
        st.packet_count = (st.packet_count or 0) + 1
        return st

    async def _apply_position(self, s: AsyncSession, st: Station, pos: aprs.Position, now: datetime) -> None:
        moved = (
            st.lat is None or st.lon is None or abs(st.lat - pos.lat) > 1e-4 or abs(st.lon - pos.lon) > 1e-4
        )
        st.lat, st.lon = pos.lat, pos.lon
        st.symbol_table, st.symbol_code = pos.symbol_table, pos.symbol_code
        st.course, st.speed_knots, st.altitude_ft = pos.course, pos.speed_knots, pos.altitude_ft
        if moved:
            if st.id is None:
                await s.flush()
            s.add(TrackPoint(station_id=st.id, ts=now, lat=pos.lat, lon=pos.lon))

    async def _on_message(
        self,
        s: AsyncSession,
        pkt: aprs.AprsPacket,
        now: datetime,
        events: list[tuple[str, dict[str, Any]]],
        acks: list[tuple[str, str]],
        queries: list[tuple[str, str, bool]],
        via: str,
    ) -> None:
        assert pkt.addressee is not None and pkt.text is not None
        if self.is_blocked(pkt.source):
            return  # no ack, no reply, nothing kept
        muted = self.is_muted(pkt.source)
        to_me = pkt.addressee.upper() == self.mycall
        # Group messages (CQ, QST, ...) are for everyone listening: shown as
        # incoming in a conversation named after the group, never acked.
        to_group = (
            not to_me and pkt.addressee.upper() in self.cfg.groups and pkt.source.upper() != self.mycall
        )
        if to_me and pkt.text.startswith("?"):
            queries.append((pkt.source, pkt.text, True))
        if to_me and pkt.reply_ack:
            await self._on_ack(s, pkt.source, pkt.reply_ack, False, events)
        if to_me and pkt.msgno:
            acks.append((pkt.source, pkt.msgno))
        # Duplicate suppression: digipeated copies and retries.
        dup_q = select(Message.id).where(
            Message.source == pkt.source[:16],
            Message.addressee == pkt.addressee[:16],
            Message.text == pkt.text[:255],
            Message.ts > now - DUPLICATE_WINDOW,
        )
        if pkt.msgno:
            dup_q = dup_q.where(Message.msgno == pkt.msgno)
        if (await s.execute(dup_q.limit(1))).first() is not None:
            return
        if (
            to_me
            and self.cfg.away_enabled
            and self.cfg.away_text
            and not muted
            and not pkt.text.startswith(("?", "AA:"))  # never answer queries or other auto-replies
            and self._query_allowed((pkt.source, "away"), 3600)
        ):
            self._auto_replies.append((pkt.source, f"AA:{self.cfg.away_text}"[:67]))
        msg = Message(
            ts=now,
            direction="in" if (to_me or to_group) else "ovh",
            source=pkt.source[:16],
            addressee=pkt.addressee[:16],
            peer=pkt.addressee.upper()[:16] if to_group else pkt.source[:16],
            text=pkt.text[:255],
            msgno=pkt.msgno,
            status="received",
            tries=0,
            read=muted or not (to_me or to_group),
            via=via,
        )
        s.add(msg)
        await s.flush()
        events.append(("message", dump(schemas.MessageOut, msg)))

    async def _on_ack(
        self,
        s: AsyncSession,
        source: str,
        msgno: str,
        rejected: bool,
        events: list[tuple[str, dict[str, Any]]],
    ) -> None:
        res = await s.execute(
            select(Message).where(
                Message.direction == "out",
                Message.addressee == source.upper()[:16],
                Message.msgno == msgno,
            )
        )
        for msg in res.scalars():
            if msg.status in ("pending", "failed", "cancelled"):
                msg.status = "rejected" if rejected else "acked"
                msg.next_try = None
                events.append(("message", dump(schemas.MessageOut, msg)))

    async def _on_bulletin(
        self,
        s: AsyncSession,
        pkt: aprs.AprsPacket,
        now: datetime,
        events: list[tuple[str, dict[str, Any]]],
        via: str,
    ) -> None:
        assert pkt.bulletin_id is not None and pkt.text is not None
        if self.is_blocked(pkt.source):
            return
        group = (pkt.bulletin_group or "")[:5]
        res = await s.execute(
            select(Bulletin).where(
                Bulletin.local.is_(False),
                Bulletin.source == pkt.source[:16],
                Bulletin.bln_id == pkt.bulletin_id,
                Bulletin.group == group,
            )
        )
        b = res.scalar_one_or_none()
        if b is None:
            b = Bulletin(
                source=pkt.source[:16],
                bln_id=pkt.bulletin_id,
                group=group,
                text=pkt.text[:255],
                first_heard=now,
                last_heard=now,
                heard_count=1,
                local=False,
                active=False,
                interval_s=0,
                tx_count=0,
            )
            s.add(b)
        else:
            if b.text != pkt.text[:255]:
                b.text = pkt.text[:255]  # same id = replacement
                b.first_heard = now
            b.last_heard = now
            b.heard_count += 1
        b.via = self._add_via(b.via, via)
        await s.flush()
        events.append(("bulletin", dump(schemas.BulletinOut, b)))

    # ------------------------------------------------------------ transmit
    async def transmit(
        self,
        info: str,
        s: AsyncSession | None = None,
        path: str | None = None,
        only: str | None = None,
    ) -> str:
        """Send one APRS info field via ``path`` (None = station default path)
        on every connection that can transmit, or just those listed in ``only``
        (comma-separated ids; unknown ids are ignored). Returns the ids used.
        Logs it to ``s`` if given (avoids a second concurrent write
        transaction), else in its own session."""
        self._require_tx()
        path = self.cfg.aprs_path if path is None else path
        digis = [p.strip() for p in path.split(",") if p.strip()]
        wanted = {i for i in (only or "").split(",") if i and self.cfg.tnc(i) is not None}
        targets = [
            (t, self.tncs[t.id])
            for t in self.cfg.tncs
            if t.enabled
            and t.transmit
            and t.id in self.tncs
            and self.tncs[t.id].can_transmit
            and (not wanted or t.id in wanted)
        ]
        if not targets:
            raise TncNotConnected(
                "the chosen connection can't transmit right now"
                if wanted
                else "no connected TNC has transmit enabled"
            )
        sent_on: list[TncConfig] = []
        for t, client in targets:
            try:
                await client.send_packet(self.mycall, self.settings.aprs_tocall, digis, info)
                sent_on.append(t)
            except (TncNotConnected, OSError, ax25.Ax25Error) as exc:
                log.warning("Send on %s failed: %s", t.name, exc)
        if not sent_on:
            raise TncNotConnected("sending failed on every TNC")
        via = ",".join(t.id for t in sent_on)[:128]
        ptype = aprs.parse(self.mycall, self.settings.aprs_tocall, [], info).type
        for t in sent_on:
            self.metrics.packet_sent(t.id, ptype, self._air_s(t.id, len(digis), len(info)))
        row = Packet(
            ts=utcnow(),
            direction="tx",
            source=self.mycall,
            dest=self.settings.aprs_tocall,
            path=path,
            info=info,
            ptype=ptype,
            tnc=", ".join(t.name for t in sent_on)[:32],
            via=via,
        )
        if s is None:
            async with self.sm() as own:
                own.add(row)
                await own.commit()
        else:
            s.add(row)
            await s.flush()
        await self.hub.broadcast("packet", dump(schemas.PacketOut, row))
        return via

    def _air_s(self, tnc_id: str, hops: int, chars: int) -> float:
        """Estimated seconds on the air of one packet with ``hops`` path entries and ``chars``
        characters of text, on a radio connection; 0 on APRS-IS, which takes no airtime."""
        t = self.cfg.tnc(tnc_id)
        if t is None or t.kind != "kiss":
            return 0.0
        st = self.settings
        return airtime_s(1, hops, chars, st.airtime_baud, st.airtime_txdelay_ms / 1000)

    def _require_tx(self) -> None:
        if not self.tx_configured:
            raise TxDisabled("set your callsign in Settings to enable transmitting")
        if self.tx_paused:
            raise TxDisabled("transmit is turned off (use the TX button to turn it back on)")

    async def set_tx_paused(self, paused: bool) -> None:
        """Operator kill switch. While paused nothing is keyed up: no sends,
        retries, beacons or automatic acks. Queued items wait, without using
        up retries, and resume when transmit is turned back on."""
        async with self.sm() as s:
            row = await s.get(AppSetting, TX_PAUSED_KEY)
            if row is None:
                s.add(AppSetting(key=TX_PAUSED_KEY, value="1" if paused else "0"))
            else:
                row.value = "1" if paused else "0"
            await s.commit()
        self.tx_paused = paused
        log.warning("Transmit %s by operator", "DISABLED" if paused else "ENABLED")
        await self.hub.broadcast("status", self.status())
        if not paused:
            self._wake.set()

    async def cancel_message(self, message_id: int) -> Message | None:
        """Stop retrying an outgoing message. A late ack still marks it acked."""
        async with self.sm() as s:
            msg = await s.get(Message, message_id)
            if msg is None or msg.direction != "out":
                return None
            if msg.status == "pending":
                msg.status = "cancelled"
                msg.next_try = None
                await s.commit()
        await self.hub.broadcast("message", dump(schemas.MessageOut, msg))
        return msg

    async def send_message(
        self, to: str, text: str, path: str | None = None, tx_on: str | None = None
    ) -> list[Message]:
        self._require_tx()
        to = to.strip().upper()
        chunks = aprs.split_text(text)
        if not chunks:
            raise aprs.AprsError("message text is empty")
        now = utcnow()
        out: list[Message] = []
        async with self.sm() as s:
            for i, chunk in enumerate(chunks):
                msg = Message(
                    ts=now + timedelta(milliseconds=i),
                    direction="out",
                    source=self.mycall,
                    addressee=to,
                    peer=to,
                    text=chunk,
                    status="pending",
                    tries=0,
                    # Stagger multi-part messages so they arrive in order.
                    next_try=now + timedelta(seconds=2 * i),
                    read=True,
                    path=path,
                    tx_on=tx_on,
                )
                s.add(msg)
                await s.flush()
                # Group messages go to everyone: nobody acks, so no number and no retries.
                msg.msgno = None if to in self.cfg.groups else str(msg.id % 100000)
                out.append(msg)
            await s.commit()
        for msg in out:
            await self.hub.broadcast("message", dump(schemas.MessageOut, msg))
        await self.tick()
        return [await self._fresh(Message, m.id) for m in out]

    async def post_bulletin(
        self,
        bln_id: str,
        group: str,
        text: str,
        interval_s: int,
        count: int | None,
        path: str | None = None,
        tx_on: str | None = None,
    ) -> Bulletin:
        self._require_tx()
        aprs.encode_bulletin(bln_id, text, group)  # validate
        bln_id, group = bln_id.upper(), group.upper()
        now = utcnow()
        async with self.sm() as s:
            res = await s.execute(
                select(Bulletin).where(
                    Bulletin.local.is_(True), Bulletin.bln_id == bln_id, Bulletin.group == group
                )
            )
            b = res.scalar_one_or_none()
            if b is None:
                b = Bulletin(
                    source=self.mycall,
                    bln_id=bln_id,
                    group=group,
                    local=True,
                    first_heard=now,
                    heard_count=0,
                    tx_count=0,
                )
                s.add(b)
            b.text = aprs.sanitize_text(text)
            b.last_heard = now
            b.interval_s = interval_s
            b.tx_remaining = count
            b.path = path
            b.tx_on = tx_on
            b.active = True
            b.next_tx = now
            await s.commit()
        await self.hub.broadcast("bulletin", dump(schemas.BulletinOut, b))
        await self.tick()
        return await self._fresh(Bulletin, b.id)

    async def stop_bulletin(self, bulletin_id: int, *, remove: bool) -> Bulletin | None:
        async with self.sm() as s:
            b = await s.get(Bulletin, bulletin_id)
            if b is None:
                return None
            if remove:
                await s.delete(b)
            else:
                b.active = False
                b.next_tx = None
            await s.commit()
        if remove:
            await self.hub.broadcast("bulletin_deleted", {"id": bulletin_id})
        else:
            await self.hub.broadcast("bulletin", dump(schemas.BulletinOut, b))
        return b

    async def upsert_object(self, data: schemas.ObjectIn) -> LocalObject:
        self._require_tx()
        aprs.encode_object(data.name, data.lat, data.lon, data.symbol_table, data.symbol_code)
        now = utcnow()
        async with self.sm() as s:
            res = await s.execute(select(LocalObject).where(LocalObject.name == data.name))
            obj = res.scalar_one_or_none()
            if obj is None:
                obj = LocalObject(name=data.name, created=now, tx_count=0)
                s.add(obj)
            obj.lat, obj.lon = data.lat, data.lon
            obj.symbol_table, obj.symbol_code = data.symbol_table, data.symbol_code
            obj.comment = data.comment
            obj.interval_s = data.interval_s
            obj.tx_remaining = data.count
            obj.path = data.path
            obj.tx_on = data.tx_on
            obj.killed = False
            obj.active = True
            obj.next_tx = now
            await s.commit()
        await self.hub.broadcast("object", dump(schemas.LocalObjectOut, obj))
        await self.tick()
        return await self._fresh(LocalObject, obj.id)

    async def kill_object(self, object_id: int) -> LocalObject | None:
        self._require_tx()
        async with self.sm() as s:
            obj = await s.get(LocalObject, object_id)
            if obj is None:
                return None
            obj.killed = True
            obj.active = True
            obj.tx_remaining = KILL_REPEATS
            obj.interval_s = KILL_INTERVAL_S
            obj.next_tx = utcnow()
            await s.commit()
        await self.hub.broadcast("object", dump(schemas.LocalObjectOut, obj))
        await self.tick()
        return await self._fresh(LocalObject, obj.id)

    async def delete_object(self, object_id: int) -> bool:
        async with self.sm() as s:
            obj = await s.get(LocalObject, object_id)
            if obj is None:
                return False
            name = obj.name
            await s.delete(obj)
            st = await self._get_station(s, name)
            if st is not None and st.local:
                await s.delete(st)
            await s.commit()
        await self.hub.broadcast("object_deleted", {"id": object_id, "name": name})
        return True

    async def _fresh[T: (Message, Bulletin, LocalObject)](self, model: type[T], row_id: int) -> T:
        """Re-read a row after ``tick()`` changed it in another session."""
        async with self.sm() as s:
            row = await s.get(model, row_id)
        assert row is not None
        return row

    async def mark_read(self, peer: str) -> None:
        async with self.sm() as s:
            res = await s.execute(
                select(Message).where(
                    Message.peer == peer, Message.direction == "in", Message.read.is_(False)
                )
            )
            for m in res.scalars():
                m.read = True
            await s.commit()

    # ----------------------------------------------------------- scheduler
    async def _scheduler(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("Scheduler tick failed")
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=TICK_SECONDS)

    async def tick(self) -> None:
        """Send whatever is due: message retries, object and bulletin beacons."""
        async with self._tick_lock:
            now = utcnow()
            # While TX is off, leave queued items untouched (no retries used,
            # schedules not pushed back) so they go out as soon as it's back on.
            if self.tx_configured and not self.tx_paused:
                await self._tick_beacon(now)
                await self._tick_status(now)
                await self._tick_messages(now)
                await self._tick_objects(now)
                await self._tick_bulletins(now)
            if now - self._last_prune > timedelta(hours=1):
                await self._prune(now)
                self._last_prune = now
            if now - self._last_health > timedelta(seconds=HEALTH_CHECK_S):
                self._last_health = now
                await self._check_health(now)
            if time.monotonic() >= self._heard_next:
                await self._track_heard(now)

    def radio_bands(self) -> dict[str, str]:
        """Each radio connection and the kind of signal it receives."""
        return {t.id: t.radio_band for t in self.cfg.tncs if t.kind == "kiss"}

    def location(self) -> tuple[float, float] | None:
        c = self.cfg
        return (c.beacon_lat, c.beacon_lon) if c.beacon_lat is not None and c.beacon_lon is not None else None

    async def _track_heard(self, now: datetime) -> None:
        """Add the next stretch of the packet log to the heard log.  After an update the first
        runs work through the whole log, a half hour of it at a time."""
        more = False
        try:
            async with self.sm() as s:
                more = await heard.advance(
                    s, self._heard, now=now, radios=self.radio_bands(), mycall=self.mycall, me=self.location()
                )
        except Exception:
            log.exception("Could not update the heard log")
        self._heard_next = time.monotonic() + (0 if more else HEARD_CHECK_S)

    async def _tick_messages(self, now: datetime) -> None:
        async with self.sm() as s:
            res = await s.execute(
                select(Message)
                .where(Message.direction == "out", Message.status == "pending", Message.next_try <= now)
                .order_by(Message.ts)
            )
            due = list(res.scalars())
            changed: list[Message] = []
            for msg in due:
                if msg.tries >= self.settings.message_max_tries:
                    msg.status = "failed"
                    msg.next_try = None
                    changed.append(msg)
                    continue
                try:
                    msg.via = await self.transmit(
                        aprs.encode_message(msg.addressee, msg.text, msg.msgno), s, msg.path, msg.tx_on
                    )
                except (TncNotConnected, TxDisabled):
                    msg.next_try = now + timedelta(seconds=5)
                    continue
                except aprs.AprsError as exc:
                    # It can never be sent (an addressee that is too long, say).  Give up on
                    # this one, so the messages and beacons after it still go out.
                    log.warning("Message %s to %s cannot be sent: %s", msg.id, msg.addressee, exc)
                    msg.status = "failed"
                    msg.next_try = None
                    changed.append(msg)
                    continue
                msg.tries += 1
                if msg.msgno is None:  # group message: sent once, done
                    msg.status = "sent"
                    msg.next_try = None
                    changed.append(msg)
                    continue
                backoff = self.settings.message_retry_seconds * 2 ** (msg.tries - 1)
                msg.next_try = now + timedelta(seconds=min(backoff, 600))
                changed.append(msg)
            await s.commit()
        for msg in changed:
            await self.hub.broadcast("message", dump(schemas.MessageOut, msg))

    async def _tick_objects(self, now: datetime) -> None:
        async with self.sm() as s:
            res = await s.execute(
                select(LocalObject).where(LocalObject.active.is_(True), LocalObject.next_tx <= now)
            )
            changed: list[LocalObject] = []
            stations: list[Station] = []
            for obj in res.scalars():
                info = aprs.encode_object(
                    obj.name,
                    obj.lat,
                    obj.lon,
                    obj.symbol_table,
                    obj.symbol_code,
                    obj.comment,
                    alive=not obj.killed,
                    when=now,
                )
                try:
                    await self.transmit(info, s, obj.path, obj.tx_on)
                except (TncNotConnected, TxDisabled):
                    obj.next_tx = now + timedelta(seconds=10)
                    continue
                self._after_tx(obj, now)
                changed.append(obj)
                stations.append(await self._mirror_object(s, obj, now))
            await s.commit()
        for obj in changed:
            await self.hub.broadcast("object", dump(schemas.LocalObjectOut, obj))
        for st in stations:
            await self.hub.broadcast("station", dump(schemas.StationOut, st))

    async def _mirror_object(self, s: AsyncSession, obj: LocalObject, now: datetime) -> Station:
        """Show our own object on the map like any heard object."""
        st = await self._upsert_station(s, obj.name, "object", self.mycall, now)
        st.local = True
        await self._track_own(s, st, obj.lat, obj.lon, now)
        st.lat, st.lon = obj.lat, obj.lon
        st.symbol_table, st.symbol_code = obj.symbol_table, obj.symbol_code
        area, rest = aprs.parse_area(
            aprs.Position(obj.lat, obj.lon, obj.symbol_table, obj.symbol_code), obj.comment
        )
        st.area = area
        st.comment = rest.strip() if area else obj.comment
        st.alive = not obj.killed
        st.path = self.cfg.aprs_path if obj.path is None else obj.path
        await s.flush()
        return st

    @staticmethod
    async def _track_own(s: AsyncSession, st: Station, lat: float, lon: float, now: datetime) -> None:
        """Record a track point when one of our own things (beacon, object) moves."""
        if (
            st.lat is not None
            and st.lon is not None
            and abs(st.lat - lat) < 1e-4
            and abs(st.lon - lon) < 1e-4
        ):
            return
        if st.id is None:
            await s.flush()
        s.add(TrackPoint(station_id=st.id, ts=now, lat=lat, lon=lon))

    async def _tick_bulletins(self, now: datetime) -> None:
        async with self.sm() as s:
            res = await s.execute(
                select(Bulletin).where(
                    Bulletin.local.is_(True), Bulletin.active.is_(True), Bulletin.next_tx <= now
                )
            )
            changed: list[Bulletin] = []
            for b in res.scalars():
                try:
                    await self.transmit(aprs.encode_bulletin(b.bln_id, b.text, b.group), s, b.path, b.tx_on)
                except (TncNotConnected, TxDisabled):
                    b.next_tx = now + timedelta(seconds=10)
                    continue
                self._after_tx(b, now)
                changed.append(b)
            await s.commit()
        for b in changed:
            await self.hub.broadcast("bulletin", dump(schemas.BulletinOut, b))

    @staticmethod
    def _after_tx(item: LocalObject | Bulletin, now: datetime) -> None:
        item.last_tx = now
        item.tx_count += 1
        if item.tx_remaining is not None:
            item.tx_remaining -= 1
            if item.tx_remaining <= 0:
                item.active = False
                item.next_tx = None
                return
        item.next_tx = now + timedelta(seconds=item.interval_s)

    async def _check_health(self, now: datetime) -> None:
        """Notice a radio that has gone quiet, and transmissions that nobody repeats.  What is
        found is kept in ``self.health`` for the header and raised once as an alert."""
        found: dict[tuple[str, str], tuple[str, str]] = {}  # (kind, connection id) -> (name, text)
        before = {(w["kind"], w["conn"]): w for w in self.health}
        radios = [t for t in self.cfg.tncs if t.kind == "kiss" and t.enabled]
        days = max(1, min(7, self.settings.packet_retention_days))
        async with self.sm() as s:
            for t in radios:
                c = self.tncs.get(t.id)
                if c is None or not c.connected or not c.connected_since:
                    continue  # offline is its own, louder, warning
                key = ("quiet", t.id)
                up_h = (time.time() - c.connected_since) / 3600
                if up_h < QUIET_MIN_WINDOW_H:
                    if key in before:  # just reconnected: too soon to say it has recovered
                        found[key] = (t.name, before[key]["text"])
                    continue
                others = [Packet.direction == "rx", Packet.via == t.id, Packet.source != self.mycall]

                async def heard_since(start: datetime, others: list[Any] = others) -> int:
                    q = select(func.count()).select_from(Packet).where(*others, Packet.ts >= start)
                    return int((await s.execute(q)).scalar_one())

                first, last, week = (
                    await s.execute(
                        select(func.min(Packet.ts), func.max(Packet.ts), func.count()).where(
                            *others, Packet.ts >= now - timedelta(days=days)
                        )
                    )
                ).one()
                text = ""
                if t.expect_per_hour:
                    # 1. The operator's own minimum, over long enough to expect a dozen packets.
                    window_h = min(
                        up_h, max(QUIET_WINDOW_H, min(24.0, QUIET_MIN_EXPECTED / t.expect_per_hour))
                    )
                    recent = await heard_since(now - timedelta(hours=window_h))
                    if t.expect_per_hour * window_h >= 3 and recent < t.expect_per_hour * window_h:
                        text = (
                            f"{t.name} has gone quiet: {_count(recent, 'packet')} heard in the last "
                            f"{_span(window_h)}, where at least {t.expect_per_hour} an hour is expected."
                        )
                if not text and first is not None:
                    # 2. Far less than in the same hours of the earlier days there is a record of.
                    # Traffic follows the clock (mobiles by day, little at night), so an average
                    # over the whole week would call every night quiet.
                    window_h = min(QUIET_WINDOW_H, up_h)
                    start = now - timedelta(hours=window_h)
                    same_hours = []
                    for back in range(1, days + 1):
                        if start - timedelta(days=back) < first:
                            break
                        same_hours.append(
                            and_(
                                Packet.ts >= start - timedelta(days=back),
                                Packet.ts < now - timedelta(days=back),
                            )
                        )
                    if len(same_hours) >= QUIET_MIN_DAYS:
                        earlier = (
                            await s.execute(
                                select(func.count()).select_from(Packet).where(*others, or_(*same_hours))
                            )
                        ).scalar_one()
                        expected = earlier / len(same_hours)
                        recent = await heard_since(start)
                        if expected >= QUIET_MIN_EXPECTED and recent <= QUIET_FRACTION * expected:
                            text = (
                                f"{t.name} has gone quiet: {_count(recent, 'packet')} heard in the last "
                                f"{_span(window_h)}, where about {expected / window_h:.0f} an hour is usual "
                                "at this time of day."
                            )
                if not text and last is not None and up_h >= QUIET_WINDOW_H:
                    # 3. Nothing at all for a day, after a week in which it did hear things.
                    silent_h = (now - last).total_seconds() / 3600
                    if silent_h >= SILENT_AFTER_H and week >= SILENT_MIN_BEFORE:
                        text = (
                            f"{t.name} has heard nothing for {_span(silent_h)}. Its last packet was on "
                            f"{last:%-d %b at %H:%M} UTC; it heard {week} earlier in the week."
                        )
                if text:
                    found[key] = (t.name, f"{text} Check the radio, its audio level and the antenna.")

            sending = [t.id for t in radios if t.transmit]
            if sending:
                since = now - timedelta(hours=UNHEARD_WINDOW_H)
                sent = (
                    await s.execute(
                        select(func.count())
                        .select_from(Packet)
                        .where(
                            Packet.direction == "tx",
                            Packet.ts >= since,
                            Packet.path != "",
                            via_is(Packet.via, sending),
                        )
                    )
                ).scalar_one()
                if sent >= UNHEARD_MIN_SENT:
                    # Our own packet coming back: repeated by a digipeater (a used hop, marked *)
                    # or passed to the internet by an iGate (a q construct).
                    back = (
                        await s.execute(
                            select(func.count())
                            .select_from(Packet)
                            .where(
                                Packet.direction == "rx",
                                Packet.ts >= since,
                                Packet.source == self.mycall,
                                or_(Packet.path.like("%*%"), Packet.path.like("%qA%")),
                            )
                        )
                    ).scalar_one()
                    if back == 0:
                        found[("unheard", "")] = (
                            "Transmit",
                            f"Nobody is repeating you: none of the {sent} packets sent by radio in the last "
                            f"{UNHEARD_WINDOW_H} hours was heard back from a digipeater or an iGate. "
                            "Check transmit power, the antenna and the path.",
                        )

            health = [
                {
                    "kind": kind,
                    "conn": conn,
                    "name": name,
                    "text": text,
                    "since": before[(kind, conn)]["since"] if (kind, conn) in before else now.isoformat(),
                }
                for (kind, conn), (name, text) in found.items()
            ]
            events: list[tuple[str, dict[str, Any]]] = []
            mono = time.monotonic()
            for w in health:
                key = (w["kind"], w["conn"])
                if (
                    key in before
                    or mono - self._alerted.get((f"health:{w['conn']}", w["kind"]), -1e9)
                    < HEALTH_ALERT_AGAIN_S
                ):
                    continue
                self._alerted[(f"health:{w['conn']}", w["kind"])] = mono
                alert = Alert(
                    ts=now, kind=w["kind"], station=w["name"][:16], text=w["text"][:255], read=False
                )
                s.add(alert)
                await s.flush()
                events.append(("alert", dump(schemas.AlertOut, alert)))
            await s.commit()
        changed = [(w["kind"], w["conn"], w["text"]) for w in health] != [
            (w["kind"], w["conn"], w["text"]) for w in self.health
        ]
        self.health = health
        for kind, payload in events:
            await self.hub.broadcast(kind, payload)
        if changed:
            await self.hub.broadcast("status", self.status())

    async def _prune(self, now: datetime) -> None:
        """Drop what is past its keeping time: the packet log and graphs, then the stations,
        objects, overheard messages and other stations' bulletins that have gone quiet."""
        st, c = self.settings, self.cfg
        cutoff = now - timedelta(days=st.packet_retention_days)
        async with self.sm() as s:
            await s.execute(delete(Packet).where(Packet.ts < cutoff))
            await s.execute(delete(TrackPoint).where(TrackPoint.ts < cutoff))
            await s.execute(delete(WeatherReport).where(WeatherReport.ts < cutoff))
            await s.execute(delete(TelemetryReport).where(TelemetryReport.ts < cutoff))

            quiet = [
                and_(Station.kind.in_(kinds), Station.last_heard < now - timedelta(days=days))
                for days, kinds in (
                    (st.station_retention_days, ("station",)),
                    (st.object_retention_days, ("object", "item")),
                )
                if days > 0
            ]
            gone: list[tuple[int, str]] = []
            if quiet:
                rows = await s.execute(
                    select(Station.id, Station.name, Station.source).where(
                        or_(*quiet), Station.local.is_not(True)
                    )
                )
                # Your own station and objects (local) stay, and so does anything on the watch list.
                gone = [
                    (row_id, name)
                    for row_id, name, source in rows.tuples()
                    if name != self.mycall and not (c.watch_calls and c.matches(c.watch_calls, name, source))
                ]
            for at in range(0, len(gone), 500):
                ids = [row_id for row_id, _ in gone[at : at + 500]]
                names = [name for _, name in gone[at : at + 500]]
                await s.execute(delete(TrackPoint).where(TrackPoint.station_id.in_(ids)))
                await s.execute(delete(WeatherReport).where(WeatherReport.station_id.in_(ids)))
                await s.execute(delete(TelemetryReport).where(TelemetryReport.station_id.in_(ids)))
                await s.execute(delete(TelemetryDef).where(TelemetryDef.station.in_(names)))
                await s.execute(delete(Station).where(Station.id.in_(ids)))

            messages = bulletins = 0
            if st.overheard_retention_days > 0:
                old = now - timedelta(days=st.overheard_retention_days)
                messages = _rowcount(
                    await s.execute(delete(Message).where(Message.direction == "ovh", Message.ts < old))
                )
                bulletins = _rowcount(
                    await s.execute(
                        delete(Bulletin).where(Bulletin.local.is_not(True), Bulletin.last_heard < old)
                    )
                )
            await heard.prune(s, now=now, keep_days=st.heard_retention_days, radios=list(self.radio_bands()))
            await s.commit()
        if gone or messages or bulletins:
            log.info(
                "Forgot %d stations and objects not heard lately, %d overheard messages and %d bulletins",
                len(gone),
                messages,
                bulletins,
            )
