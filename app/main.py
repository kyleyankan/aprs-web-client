import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

from app.api.routes import router, tiles_router, ws_router
from app.api.v1 import router as v1_router
from app.core.config import Settings, get_settings
from app.core.db import make_engine, make_sessionmaker
from app.models import Base
from app.services.hub import EventHub
from app.services.station import AprsStation
from app.services.tilecache import BUILTIN_PROVIDERS, TileManager, TileProvider
from app.services.tiles import TileSource

STATIC_DIR = Path(__file__).parent / "static"


class AppFiles(StaticFiles):
    """The app's own pages, scripts and styles. Browsers must check for a newer
    copy on every load (a cheap "not modified" answer when nothing changed), so
    an update shows up on reload instead of whenever the browser's cache expires."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings.database_url)
        if engine.dialect.name == "sqlite":
            # PostgreSQL is managed by Alembic; SQLite (tests / quick runs) is not.
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        station = AprsStation(settings, make_sessionmaker(engine), EventHub())
        app.state.station = station
        tiles = TileManager(
            settings.tiles_dir,
            TileSource(settings.mbtiles_path, settings.tiles_dir),
            _providers(settings),
            autocache=settings.tile_autocache,
            prefetch_depth=settings.tile_prefetch_depth,
        )
        tiles.on_progress = lambda job: station.hub.broadcast("tile_job", job)
        tiles.on_prefetch = lambda st: station.hub.broadcast("tile_prefetch", st)
        app.state.tiles = tiles
        await station.start()
        try:
            yield
        finally:
            await tiles.close()
            await station.stop()
            await engine.dispose()

    app = FastAPI(title="APRS Web Client", lifespan=lifespan)
    app.include_router(router)
    app.include_router(v1_router)
    app.include_router(tiles_router)
    app.include_router(ws_router)
    app.mount("/", AppFiles(directory=STATIC_DIR, html=True), name="static")
    return app


def _providers(settings: Settings) -> list[TileProvider]:
    providers = list(BUILTIN_PROVIDERS)
    if settings.tile_custom_url:
        providers.append(
            TileProvider(
                "custom",
                settings.tile_custom_name,
                settings.tile_custom_url,
                settings.tile_custom_attribution,
                settings.tile_custom_maxzoom,
                20_000,
            )
        )
    return providers


app = create_app()
