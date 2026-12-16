from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.plugins.manager import PluginManager
from app.services.station import AprsStation
from app.services.tilecache import TileManager


def get_station(request: Request) -> AprsStation:
    station: AprsStation = request.app.state.station
    return station


def get_plugins(request: Request) -> PluginManager:
    plugins: PluginManager = request.app.state.plugins
    return plugins


def get_tiles(request: Request) -> TileManager:
    tiles: TileManager = request.app.state.tiles
    return tiles


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    station: AprsStation = request.app.state.station
    async with station.sm() as session:
        yield session
