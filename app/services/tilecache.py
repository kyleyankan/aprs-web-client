"""Offline map tiles: a local MBTiles cache per tile provider, a bulk area
downloader, and read-through caching of tiles viewed while online.

Tiles are stored in standard MBTiles files under ``<tiles_dir>/cache/`` so
they can also be opened by other tools.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from app.services.tiles import TileSource

log = logging.getLogger(__name__)

MAX_JOB_TILES = 150_000
DOWNLOAD_CONCURRENCY = 4
USER_AGENT = "aprs-web-client/0.1 (offline tile cache)"
OFFLINE_BACKOFF_S = 60.0
PREFETCH_MAX_TILES = 1500  # per viewed area
PREFETCH_CONCURRENCY = 2  # gentler than explicit downloads
PREFETCH_MARGIN = 0.5  # extra area around the view, as a fraction of its size
MAX_LAT = 85.05112878


# --------------------------------------------------------------------------- providers


@dataclass(frozen=True)
class TileProvider:
    id: str
    name: str
    url: str  # {z} {x} {y} placeholders
    attribution: str
    maxzoom: int
    bytes_per_tile: int  # rough average, for size estimates

    def tile_url(self, z: int, x: int, y: int) -> str:
        return self.url.format(z=z, x=x, y=y)


_USGS = "https://basemap.nationalmap.gov/arcgis/rest/services/{svc}/MapServer/tile/{{z}}/{{y}}/{{x}}"

# Public-domain US Government data; bulk download is permitted.
BUILTIN_PROVIDERS = [
    TileProvider("usgs-topo", "USGS Topo", _USGS.format(svc="USGSTopo"), "USGS The National Map", 16, 35_000),
    TileProvider(
        "usgs-imagery",
        "USGS Imagery",
        _USGS.format(svc="USGSImageryOnly"),
        "USDA, USGS The National Map",
        16,
        28_000,
    ),
    TileProvider(
        "usgs-relief",
        "USGS Shaded Relief",
        _USGS.format(svc="USGSShadedReliefOnly"),
        "USGS The National Map: 3D Elevation Program",
        16,
        15_000,
    ),
    # Note: USGS retired its "USGSImageryTopo" service in 2026; don't re-add it.
]


# --------------------------------------------------------------------------- tile math


def lonlat_to_tile(lon: float, lat: float, z: int) -> tuple[int, int]:
    n = 1 << z
    lat = max(-MAX_LAT, min(MAX_LAT, lat))
    x = int((lon + 180.0) / 360.0 * n)
    lat_r = math.radians(lat)
    y = int((1.0 - math.asinh(math.tan(lat_r)) / math.pi) / 2.0 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


@dataclass(frozen=True)
class BBox:
    west: float
    south: float
    east: float
    north: float

    def validate(self) -> None:
        if not (-180 <= self.west < self.east <= 180):
            raise ValueError("west must be less than east, both within -180..180")
        if not (-90 <= self.south < self.north <= 90):
            raise ValueError("south must be less than north, both within -90..90")

    def tile_range(self, z: int) -> tuple[int, int, int, int]:
        x0, y0 = lonlat_to_tile(self.west, self.north, z)
        x1, y1 = lonlat_to_tile(self.east, self.south, z)
        return x0, x1, y0, y1


def count_tiles(bbox: BBox, zmin: int, zmax: int) -> int:
    total = 0
    for z in range(zmin, zmax + 1):
        x0, x1, y0, y1 = bbox.tile_range(z)
        total += (x1 - x0 + 1) * (y1 - y0 + 1)
    return total


def iter_tiles(bbox: BBox, zmin: int, zmax: int) -> Iterator[tuple[int, int, int]]:
    for z in range(zmin, zmax + 1):
        x0, x1, y0, y1 = bbox.tile_range(z)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                yield z, x, y


def sniff_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


# --------------------------------------------------------------------------- storage


class TileStore:
    """A writable MBTiles file. Thread-safe; call from worker threads."""

    def __init__(self, path: Path, name: str, attribution: str) -> None:
        self.path = path
        self._name = name
        self._attribution = attribution
        self._local = threading.local()
        self._write_lock = threading.Lock()

    @property
    def exists(self) -> bool:
        return self.path.is_file()

    def _conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS tiles (
                    zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB,
                    PRIMARY KEY (zoom_level, tile_column, tile_row)
                );
                -- Not part of the MBTiles spec (other tools ignore it): areas you downloaded.
                CREATE TABLE IF NOT EXISTS download_areas (
                    id INTEGER PRIMARY KEY, west REAL, south REAL, east REAL, north REAL,
                    zmin INTEGER, zmax INTEGER, tiles INTEGER, state TEXT, created REAL, finished REAL
                );
                """
            )
            conn.executemany(
                "INSERT OR IGNORE INTO metadata (name, value) VALUES (?, ?)",
                [
                    ("name", self._name),
                    ("format", "png"),
                    ("type", "baselayer"),
                    ("attribution", self._attribution),
                    ("version", "1"),
                ],
            )
            conn.commit()
            self._local.conn = conn
        return conn

    @staticmethod
    def _tms(z: int, y: int) -> int:
        return (1 << z) - 1 - y

    def get(self, z: int, x: int, y: int) -> bytes | None:
        if not self.exists:
            return None
        row = (
            self._conn()
            .execute(
                "SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?",
                (z, x, self._tms(z, y)),
            )
            .fetchone()
        )
        return bytes(row[0]) if row else None

    def missing(self, tiles: list[tuple[int, int, int]]) -> list[tuple[int, int, int]]:
        if not self.exists:
            return tiles
        conn = self._conn()
        out = []
        for z, x, y in tiles:
            hit = conn.execute(
                "SELECT 1 FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?",
                (z, x, self._tms(z, y)),
            ).fetchone()
            if hit is None:
                out.append((z, x, y))
        return out

    def put_many(self, tiles: list[tuple[int, int, int, bytes]]) -> None:
        if not tiles:
            return
        with self._write_lock:
            conn = self._conn()
            conn.executemany(
                "INSERT OR REPLACE INTO tiles (zoom_level, tile_column, tile_row, tile_data) "
                "VALUES (?, ?, ?, ?)",
                [(z, x, self._tms(z, y), sqlite3.Binary(d)) for z, x, y, d in tiles],
            )
            conn.commit()

    def stats(self) -> dict[str, Any]:
        if not self.exists:
            return {"tiles": 0, "bytes": 0, "zooms": {}}
        rows = (
            self._conn()
            .execute("SELECT zoom_level, COUNT(*), SUM(LENGTH(tile_data)) FROM tiles GROUP BY zoom_level")
            .fetchall()
        )
        zooms = {int(z): int(n) for z, n, _ in rows}
        return {
            "tiles": sum(zooms.values()),
            "bytes": int(sum(b or 0 for _, _, b in rows)),
            "zooms": zooms,
        }

    def coverage(self, z: int, x0: int, x1: int, y0: int, y1: int, limit: int = 5000) -> list[list[int]]:
        """Saved tiles at zoom ``z`` within an x/y range (XYZ coordinates)."""
        if not self.exists:
            return []
        n = 1 << z
        rows = (
            self._conn()
            .execute(
                "SELECT tile_column, tile_row FROM tiles WHERE zoom_level=? AND tile_column BETWEEN ? AND ? "
                "AND tile_row BETWEEN ? AND ? LIMIT ?",
                (z, x0, x1, n - 1 - y1, n - 1 - y0, limit),
            )
            .fetchall()
        )
        return [[int(x), n - 1 - int(r)] for x, r in rows]

    def add_area(self, bbox: BBox, zmin: int, zmax: int, tiles: int) -> int:
        with self._write_lock:
            conn = self._conn()
            cur = conn.execute(
                "INSERT INTO download_areas (west, south, east, north, zmin, zmax, tiles, state, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?)",
                (bbox.west, bbox.south, bbox.east, bbox.north, zmin, zmax, tiles, time.time()),
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    def finish_area(self, area_id: int, state: str) -> None:
        with self._write_lock:
            conn = self._conn()
            conn.execute(
                "UPDATE download_areas SET state=?, finished=? WHERE id=?", (state, time.time(), area_id)
            )
            conn.commit()

    def areas(self) -> list[dict[str, Any]]:
        if not self.exists:
            return []
        rows = (
            self._conn()
            .execute(
                "SELECT id, west, south, east, north, zmin, zmax, tiles, state, created, finished "
                "FROM download_areas ORDER BY created DESC"
            )
            .fetchall()
        )
        keys = (
            "id",
            "west",
            "south",
            "east",
            "north",
            "zmin",
            "zmax",
            "tiles",
            "state",
            "created",
            "finished",
        )
        return [dict(zip(keys, r, strict=True)) for r in rows]

    def forget_area(self, area_id: int) -> None:
        with self._write_lock:
            conn = self._conn()
            conn.execute("DELETE FROM download_areas WHERE id=?", (area_id,))
            conn.commit()

    def close(self) -> None:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def delete(self) -> None:
        with self._write_lock:
            self.close()
            for suffix in ("", "-wal", "-shm"):
                p = Path(str(self.path) + suffix)
                if p.exists():
                    p.unlink()


# --------------------------------------------------------------------------- jobs


@dataclass
class DownloadJob:
    provider: str
    bbox: BBox
    zmin: int
    zmax: int
    total: int
    state: str = "running"  # running / done / cancelled / error
    fetched: int = 0
    skipped: int = 0  # already stored
    missing: int = 0  # provider has no tile there (404)
    failed: int = 0
    bytes: int = 0
    error: str | None = None
    area_id: int = 0
    started: float = field(default_factory=time.time)
    finished: float | None = None

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["bbox"] = asdict(self.bbox)
        d["processed"] = self.fetched + self.skipped + self.missing + self.failed
        return d


ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


class _Offline(Exception):
    pass


class TileManager:
    """All map layers: the user's own tiles (``local``) plus one download
    cache per provider."""

    def __init__(
        self,
        tiles_dir: str,
        local: TileSource,
        providers: list[TileProvider],
        *,
        autocache: bool = True,
        prefetch_depth: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.local = local
        self.providers = {p.id: p for p in providers}
        self.autocache = autocache
        cache_dir = Path(tiles_dir) / "cache"
        self.stores = {
            p.id: TileStore(cache_dir / f"{p.id}.mbtiles", p.name, p.attribution) for p in providers
        }
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=5.0),
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
            transport=transport,
        )
        self._offline_until = 0.0
        self.job: DownloadJob | None = None
        self._job_task: asyncio.Task[None] | None = None
        self.on_progress: ProgressCallback | None = None
        self.prefetch_depth = prefetch_depth
        self.on_prefetch: ProgressCallback | None = None
        self._prefetch_queue: asyncio.Queue[tuple[str, BBox, int, int]] = asyncio.Queue()
        self._prefetch_task: asyncio.Task[None] | None = None
        self.prefetch_state: dict[str, Any] = {
            "active": False,
            "layer": None,
            "total": 0,
            "done": 0,
            "saved": 0,
        }

    async def close(self) -> None:
        if self._prefetch_task is not None:
            self._prefetch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._prefetch_task
        await self.cancel_job()
        await self._client.aclose()
        for store in self.stores.values():
            store.close()

    # ---- layers
    async def layers(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if self.local.kind is not None:
            out.append(
                {
                    "id": "local",
                    "name": "My tiles",
                    "attribution": "",
                    "minzoom": self.local.minzoom,
                    "maxzoom": self.local.maxzoom,
                    "tiles": None,
                    "bytes": None,
                    "downloadable": False,
                    "autocache": False,
                }
            )
        for pid, p in self.providers.items():
            st = await asyncio.to_thread(self.stores[pid].stats)
            areas = await asyncio.to_thread(self.stores[pid].areas)
            zooms = st["zooms"]
            out.append(
                {
                    "id": pid,
                    "name": p.name,
                    "attribution": p.attribution,
                    "minzoom": 0,
                    # With auto-cache on, any zoom can be fetched; else only what's stored.
                    "maxzoom": p.maxzoom if self.autocache else (max(zooms) if zooms else 0),
                    "tiles": st["tiles"],
                    "bytes": st["bytes"],
                    "zooms": zooms,
                    "downloadable": True,
                    "autocache": self.autocache,
                    "bytes_per_tile": p.bytes_per_tile,
                    "provider_maxzoom": p.maxzoom,
                    "areas": areas,
                }
            )
        return out

    async def get_tile(self, layer: str, z: int, x: int, y: int) -> tuple[bytes, str] | None:
        if not (0 <= z <= 22 and 0 <= x < (1 << z) and 0 <= y < (1 << z)):
            return None
        if layer == "local":
            return await asyncio.to_thread(self.local.get, z, x, y) if self.local.kind else None
        store = self.stores.get(layer)
        if store is None:
            return None
        data = await asyncio.to_thread(store.get, z, x, y)
        if data is None and self.autocache and z <= self.providers[layer].maxzoom:
            try:
                data = await self._fetch(self.providers[layer], z, x, y)
            except (_Offline, httpx.HTTPError):
                data = None
            if data:
                await asyncio.to_thread(store.put_many, [(z, x, y, data)])
        return (data, sniff_mime(data)) if data else None

    @property
    def online(self) -> bool:
        return time.monotonic() >= self._offline_until

    async def _fetch(self, provider: TileProvider, z: int, x: int, y: int, retries: int = 0) -> bytes | None:
        """Fetch one tile. ``None`` = provider has no tile there.
        Raises ``_Offline`` when the network is unreachable."""
        if not self.online:
            raise _Offline()
        delay = 1.0
        for attempt in range(retries + 1):
            try:
                r = await self._client.get(provider.tile_url(z, x, y))
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                self._offline_until = time.monotonic() + OFFLINE_BACKOFF_S
                raise _Offline() from exc
            except httpx.HTTPError:
                if attempt == retries:
                    raise
                await asyncio.sleep(delay)
                delay *= 2
                continue
            if r.status_code == 200 and r.content and sniff_mime(r.content) != "application/octet-stream":
                return r.content
            if r.status_code in (404, 204) or r.status_code == 200:
                return None
            if attempt == retries:
                r.raise_for_status()
            # 429 / 5xx: back off (honour Retry-After when given)
            retry_after = r.headers.get("Retry-After", "")
            await asyncio.sleep(float(retry_after) if retry_after.isdigit() else delay)
            delay *= 2
        return None

    # ---- background download of what you look at
    def plan_prefetch(self, layer: str, bbox: BBox, zoom: int) -> tuple[BBox, int, int] | None:
        """Area and zoom range to save for a viewed map area, within the size cap."""
        p = self.providers.get(layer)
        if p is None or zoom > p.maxzoom:
            return None
        dx = (bbox.east - bbox.west) * PREFETCH_MARGIN
        dy = (bbox.north - bbox.south) * PREFETCH_MARGIN
        wide = BBox(
            max(-180.0, bbox.west - dx),
            max(-MAX_LAT, bbox.south - dy),
            min(180.0, bbox.east + dx),
            min(MAX_LAT, bbox.north + dy),
        )
        for area in (wide, bbox):
            for depth in range(self.prefetch_depth, -1, -1):
                zmax = min(zoom + depth, p.maxzoom)
                if count_tiles(area, zoom, zmax) <= PREFETCH_MAX_TILES:
                    return area, zoom, zmax
        return None

    def request_prefetch(self, layer: str, bbox: BBox, zoom: int) -> dict[str, Any]:
        if not self.autocache or self.prefetch_depth < 0:
            return {"queued": False, "reason": "auto-download is off"}
        bbox.validate()
        plan = self.plan_prefetch(layer, bbox, zoom)
        if plan is None:
            return {"queued": False, "reason": "nothing to save at this zoom"}
        # Only the most recent views matter: drop stale requests.
        while self._prefetch_queue.qsize() >= 2:
            self._prefetch_queue.get_nowait()
        self._prefetch_queue.put_nowait((layer, *plan))
        if self._prefetch_task is None or self._prefetch_task.done():
            self._prefetch_task = asyncio.create_task(self._prefetch_worker(), name="tile-prefetch")
        area, zmin, zmax = plan
        return {"queued": True, "zmin": zmin, "zmax": zmax, "tiles": count_tiles(area, zmin, zmax)}

    async def _emit_prefetch(self) -> None:
        if self.on_prefetch is not None:
            with contextlib.suppress(Exception):
                await self.on_prefetch(dict(self.prefetch_state))

    async def _prefetch_worker(self) -> None:
        while True:
            layer, area, zmin, zmax = await self._prefetch_queue.get()
            job_task = self._job_task
            if job_task is not None and not job_task.done():
                await asyncio.wait({job_task})  # an explicit download takes priority
            if not self.online:
                continue
            try:
                await self._prefetch_area(layer, area, zmin, zmax)
            except _Offline:
                while not self._prefetch_queue.empty():
                    self._prefetch_queue.get_nowait()
            finally:
                self.prefetch_state["active"] = False
                await self._emit_prefetch()

    async def _prefetch_area(self, layer: str, area: BBox, zmin: int, zmax: int) -> None:
        provider, store = self.providers[layer], self.stores[layer]
        todo: list[tuple[int, int, int]] = await asyncio.to_thread(
            store.missing, list(iter_tiles(area, zmin, zmax))
        )
        st = self.prefetch_state
        st.update(active=True, layer=layer, total=len(todo), done=0, saved=0)
        await self._emit_prefetch()
        sem = asyncio.Semaphore(PREFETCH_CONCURRENCY)

        async def one(z: int, x: int, y: int) -> tuple[int, int, int, bytes] | None:
            async with sem:
                try:
                    data = await self._fetch(provider, z, x, y, retries=1)
                except httpx.HTTPError:
                    data = None
                st["done"] += 1
                return (z, x, y, data) if data else None

        last = 0.0
        for i in range(0, len(todo), 50):
            if not self._prefetch_queue.empty():
                return  # you've moved on; save the newer view instead
            results = await asyncio.gather(*(one(*t) for t in todo[i : i + 50]))
            got = [r for r in results if r is not None]
            await asyncio.to_thread(store.put_many, got)
            st["saved"] += len(got)
            if time.monotonic() - last > 1.0:
                last = time.monotonic()
                await self._emit_prefetch()

    # ---- downloads
    def estimate(self, provider: str, bbox: BBox, zmin: int, zmax: int) -> dict[str, Any]:
        p = self._provider(provider)
        bbox.validate()
        zmax = min(zmax, p.maxzoom)
        if zmin > zmax:
            raise ValueError(f"zoom range must be within 0..{p.maxzoom}")
        n = count_tiles(bbox, zmin, zmax)
        return {"tiles": n, "bytes": n * p.bytes_per_tile, "max_tiles": MAX_JOB_TILES, "zmax": zmax}

    def _provider(self, provider: str) -> TileProvider:
        if provider not in self.providers:
            raise ValueError(f"unknown tile source {provider!r}")
        return self.providers[provider]

    async def start_job(self, provider: str, bbox: BBox, zmin: int, zmax: int) -> DownloadJob:
        if self.job is not None and self.job.state == "running":
            raise RuntimeError("a download is already running; cancel it first")
        est = self.estimate(provider, bbox, zmin, zmax)
        if est["tiles"] > MAX_JOB_TILES:
            raise ValueError(
                f"{est['tiles']:,} tiles is over the {MAX_JOB_TILES:,} limit per download; "
                "use a smaller area or lower max zoom"
            )
        self._offline_until = 0.0  # an explicit request deserves a fresh try
        job = DownloadJob(provider, bbox, zmin, est["zmax"], est["tiles"])
        job.area_id = await asyncio.to_thread(
            self.stores[provider].add_area, bbox, zmin, est["zmax"], est["tiles"]
        )
        self.job = job
        self._job_task = asyncio.create_task(self._run_job(job), name="tile-download")
        return job

    async def cancel_job(self) -> DownloadJob | None:
        task, job = self._job_task, self.job
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return job

    async def _emit(self, job: DownloadJob) -> None:
        if self.on_progress is not None:
            try:
                await self.on_progress(job.as_dict())
            except Exception:
                log.exception("tile progress callback failed")

    async def _run_job(self, job: DownloadJob) -> None:
        provider = self.providers[job.provider]
        store = self.stores[job.provider]
        sem = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)
        last_emit = 0.0

        async def one(z: int, x: int, y: int) -> tuple[int, int, int, bytes] | None:
            async with sem:
                try:
                    data = await self._fetch(provider, z, x, y, retries=3)
                except _Offline:
                    raise
                except httpx.HTTPError as exc:
                    log.debug("tile %s/%s/%s failed: %s", z, x, y, exc)
                    job.failed += 1
                    return None
                if data is None:
                    job.missing += 1
                    return None
                job.fetched += 1
                job.bytes += len(data)
                return z, x, y, data

        try:
            batch: list[tuple[int, int, int]] = []
            tiles = iter_tiles(job.bbox, job.zmin, job.zmax)
            while True:
                batch = [t for _, t in zip(range(200), tiles, strict=False)]
                if not batch:
                    break
                todo = await asyncio.to_thread(store.missing, batch)
                job.skipped += len(batch) - len(todo)
                results = await asyncio.gather(*(one(*t) for t in todo))
                await asyncio.to_thread(store.put_many, [r for r in results if r is not None])
                if time.monotonic() - last_emit > 1.0:
                    last_emit = time.monotonic()
                    await self._emit(job)
            job.state = "done"
        except asyncio.CancelledError:
            job.state = "cancelled"
            raise
        except _Offline:
            job.state = "error"
            job.error = "lost internet connection; run the same download again to resume"
        except Exception as exc:  # pragma: no cover - unexpected
            log.exception("tile download failed")
            job.state = "error"
            job.error = str(exc)
        finally:
            job.finished = time.time()
            with contextlib.suppress(Exception):
                await asyncio.to_thread(store.finish_area, job.area_id, job.state)
            await self._emit(job)

    async def coverage(self, layer: str, z: int, bbox: BBox) -> dict[str, Any]:
        store = self.stores.get(layer)
        if store is None:
            raise ValueError(f"unknown tile source {layer!r}")
        x0, x1, y0, y1 = bbox.tile_range(z)
        cells = await asyncio.to_thread(store.coverage, z, x0, x1, y0, y1)
        return {"z": z, "tiles": cells, "checked": (x1 - x0 + 1) * (y1 - y0 + 1)}

    async def forget_area(self, layer: str, area_id: int) -> None:
        self._provider(layer)
        await asyncio.to_thread(self.stores[layer].forget_area, area_id)

    async def delete_layer(self, provider: str) -> None:
        self._provider(provider)
        if self.job is not None and self.job.state == "running" and self.job.provider == provider:
            raise RuntimeError("cancel the running download for this layer first")
        await asyncio.to_thread(self.stores[provider].delete)
