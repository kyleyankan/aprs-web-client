import asyncio
from pathlib import Path

import httpx
import pytest

from app.services.tilecache import (
    MAX_JOB_TILES,
    BBox,
    TileManager,
    TileProvider,
    count_tiles,
    iter_tiles,
    lonlat_to_tile,
    sniff_mime,
)
from app.services.tiles import TileSource

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20
PROVIDER = TileProvider("test", "Test tiles", "https://tiles.test/{z}/{x}/{y}.png", "Test", 6, 1000)


class Upstream:
    """Mock tile server; records requests. Tiles with x == 1 at z >= 2 don't exist."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.down = False
        self.delay = 0.0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("network unreachable", request=request)
        if self.delay:
            await asyncio.sleep(self.delay)
        self.requests.append(request.url.path)
        assert request.headers["User-Agent"].startswith("aprs-web-client")
        _, z, x, _y = request.url.path.split("/")
        if int(z) >= 2 and int(x) == 1:
            return httpx.Response(404)
        return httpx.Response(200, content=PNG, headers={"Content-Type": "image/png"})


def manager(tmp_path: Path, upstream: Upstream, autocache: bool = True) -> TileManager:
    return TileManager(
        str(tmp_path),
        TileSource("", str(tmp_path / "none")),
        [PROVIDER],
        autocache=autocache,
        transport=httpx.MockTransport(upstream.handler),
    )


def test_tile_math() -> None:
    assert lonlat_to_tile(0, 0, 1) == (1, 1)
    assert lonlat_to_tile(-180, 85, 3) == (0, 0)
    assert lonlat_to_tile(180, -85, 3) == (7, 7)
    world = BBox(-180, -85, 180, 85)
    assert count_tiles(world, 0, 2) == 1 + 4 + 16
    assert len(list(iter_tiles(world, 0, 2))) == 21
    small = BBox(-75.5, 40.0, -75.3, 40.2)
    assert count_tiles(small, 10, 10) >= 1
    with pytest.raises(ValueError):
        BBox(10, 0, 5, 1).validate()


def test_sniff_mime() -> None:
    assert sniff_mime(PNG) == "image/png"
    assert sniff_mime(b"\xff\xd8\xff\xe0") == "image/jpeg"
    assert sniff_mime(b"RIFF\x00\x00\x00\x00WEBPVP8") == "image/webp"
    assert sniff_mime(b"<html>") == "application/octet-stream"


async def run_job(mgr: TileManager, bbox: BBox, zmin: int, zmax: int) -> dict[str, object]:
    job = await mgr.start_job("test", bbox, zmin, zmax)
    assert mgr._job_task is not None
    await mgr._job_task
    return job.as_dict()


async def test_download_stores_tiles_and_resumes(tmp_path: Path) -> None:
    up = Upstream()
    mgr = manager(tmp_path, up, autocache=False)
    world = BBox(-180, -85, 180, 85)
    first = await run_job(mgr, world, 0, 2)
    # z0:1, z1:4, z2:16 of which 4 have x==1 -> missing
    assert first["state"] == "done" and first["total"] == 21
    assert (first["fetched"], first["missing"], first["skipped"]) == (17, 4, 0)
    assert (tmp_path / "cache" / "test.mbtiles").is_file()

    # Stored tiles are served offline without hitting the network.
    up.down = True
    tile = await mgr.get_tile("test", 2, 0, 0)
    assert tile == (PNG, "image/png")
    assert await mgr.get_tile("test", 2, 1, 0) is None

    # Re-running skips what's stored and only retries the gaps.
    up.down = False
    up.requests.clear()
    again = await run_job(mgr, world, 0, 2)
    assert again["skipped"] == 17 and again["fetched"] == 0
    assert len(up.requests) == 4  # only the 404 tiles were asked for again

    layers = await mgr.layers()
    assert layers[0]["tiles"] == 17 and layers[0]["zooms"] == {0: 1, 1: 4, 2: 12}
    await mgr.close()


async def test_autocache_fetches_once_then_works_offline(tmp_path: Path) -> None:
    up = Upstream()
    mgr = manager(tmp_path, up)
    assert await mgr.get_tile("test", 3, 2, 2) == (PNG, "image/png")
    assert len(up.requests) == 1
    up.down = True
    assert await mgr.get_tile("test", 3, 2, 2) == (PNG, "image/png")  # from cache
    assert await mgr.get_tile("test", 3, 3, 3) is None  # offline miss: no error
    assert not mgr.online  # backs off instead of hammering a dead link
    assert await mgr.get_tile("test", 9, 0, 0) is None  # beyond provider max zoom
    await mgr.close()


async def test_lost_connection_stops_job_with_resume_hint(tmp_path: Path) -> None:
    up = Upstream()
    up.down = True
    mgr = manager(tmp_path, up, autocache=False)
    job = await run_job(mgr, BBox(-180, -85, 180, 85), 0, 1)
    assert job["state"] == "error" and "resume" in str(job["error"])
    await mgr.close()


async def test_cancel_and_limits(tmp_path: Path) -> None:
    up = Upstream()
    up.delay = 0.05
    mgr = manager(tmp_path, up, autocache=False)
    await mgr.start_job("test", BBox(-180, -85, 180, 85), 0, 4)
    with pytest.raises(RuntimeError):
        await mgr.start_job("test", BBox(-180, -85, 180, 85), 0, 1)  # one at a time
    await asyncio.sleep(0.1)
    job = await mgr.cancel_job()
    assert job is not None and job.state == "cancelled"
    with pytest.raises(ValueError, match="unknown tile source"):
        mgr.estimate("nope", BBox(0, 0, 1, 1), 0, 1)
    est = mgr.estimate("test", BBox(-180, -85, 180, 85), 0, 99)
    assert est["zmax"] == PROVIDER.maxzoom  # capped to the source's max zoom
    big = TileProvider("big", "Big", "https://x/{z}/{x}/{y}", "", 20, 1)
    mgr.providers["big"] = big
    with pytest.raises(ValueError, match="limit"):
        await mgr.start_job("big", BBox(-180, -85, 180, 85), 0, 12)
    assert count_tiles(BBox(-180, -85, 180, 85), 0, 12) > MAX_JOB_TILES
    await mgr.close()


async def test_delete_layer(tmp_path: Path) -> None:
    up = Upstream()
    mgr = manager(tmp_path, up)
    await mgr.get_tile("test", 1, 0, 0)
    assert (await mgr.layers())[0]["tiles"] == 1
    await mgr.delete_layer("test")
    assert not (tmp_path / "cache" / "test.mbtiles").exists()
    assert (await mgr.layers())[0]["tiles"] == 0
    await mgr.close()


async def test_download_records_area_and_coverage(tmp_path: Path) -> None:
    up = Upstream()
    mgr = manager(tmp_path, up, autocache=False)
    area = BBox(-10, -10, 10, 10)
    job = await run_job(mgr, area, 0, 3)
    layer = (await mgr.layers())[0]
    assert len(layer["areas"]) == 1
    rec = layer["areas"][0]
    assert (rec["west"], rec["north"], rec["zmin"], rec["zmax"]) == (-10, 10, 0, 3)
    assert rec["state"] == "done" and rec["tiles"] == job["total"] and rec["finished"]

    cov = await mgr.coverage("test", 3, area)
    x0, x1, y0, y1 = area.tile_range(3)
    expected = {(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1) if x != 1}
    assert {tuple(c) for c in cov["tiles"]} == expected

    await mgr.forget_area("test", rec["id"])
    assert (await mgr.layers())[0]["areas"] == []
    assert (await mgr.layers())[0]["tiles"] > 0  # forgetting keeps the tiles
    await mgr.close()


def test_prefetch_plan_respects_cap(tmp_path: Path) -> None:
    mgr = manager(tmp_path, Upstream())
    small = BBox(-75.5, 40.0, -75.4, 40.1)
    plan = mgr.plan_prefetch("test", small, 4)
    assert plan is not None
    wide, zmin, zmax = plan
    assert wide.west < small.west and wide.north > small.north  # margin added
    assert (zmin, zmax) == (4, 6)  # two deeper levels, capped at provider max zoom 6
    assert mgr.plan_prefetch("test", small, 9) is None  # beyond provider max zoom
    assert mgr.plan_prefetch("nope", small, 4) is None
    # A huge view shrinks the depth to stay under the cap.
    big_provider = TileProvider("big", "Big", "https://x/{z}/{x}/{y}", "", 18, 1)
    mgr.providers["big"] = big_provider
    plan = mgr.plan_prefetch("big", BBox(-120, 25, -70, 50), 8)
    assert plan is not None and count_tiles(plan[0], plan[1], plan[2]) <= 1500


async def test_viewing_an_area_saves_it_in_background(tmp_path: Path) -> None:
    up = Upstream()
    mgr = manager(tmp_path, up)
    events: list[dict[str, object]] = []

    async def on_prefetch(st: dict[str, object]) -> None:
        events.append(st)

    mgr.on_prefetch = on_prefetch
    res = mgr.request_prefetch("test", BBox(-20, -20, 20, 20), 3)
    assert res["queued"] is True
    assert mgr._prefetch_task is not None
    for _ in range(500):  # up to 10 s; generous for a busy machine
        if events and events[-1]["active"] is False:
            break
        await asyncio.sleep(0.02)
    assert events[-1]["active"] is False and events[-1]["saved"] > 0
    stored = (await mgr.layers())[0]["zooms"]
    assert set(stored) == {3, 4, 5}  # viewed zoom plus two deeper levels
    # Offline: a later view is skipped quietly.
    up.down = True
    mgr._offline_until = 0
    mgr.request_prefetch("test", BBox(100, 0, 120, 20), 3)
    await asyncio.sleep(0.2)
    assert not mgr.prefetch_state["active"]
    await mgr.close()


def test_prefetch_off(tmp_path: Path) -> None:
    mgr = manager(tmp_path, Upstream(), autocache=False)
    assert mgr.request_prefetch("test", BBox(0, 0, 1, 1), 3)["queued"] is False
