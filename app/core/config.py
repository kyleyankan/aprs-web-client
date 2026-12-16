from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration. Every field can be set via an env var of the same name."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Your station. Transmitting is disabled while this is N0CALL.
    mycall: str = "N0CALL"

    # KISS-over-TCP TNC (Direwolf's default KISS port is 8001).
    tnc_host: str = "host.docker.internal"
    tnc_port: int = 8001
    tnc_kiss_port: int = 0
    tnc_reconnect_seconds: float = 5.0

    # Outgoing packet addressing. APZxxx is the experimental tocall block.
    aprs_tocall: str = "APZWEB"
    aprs_path: str = "WIDE1-1,WIDE2-1"

    database_url: str = "sqlite+aiosqlite:///./aprs.db"

    message_retry_seconds: int = 30
    message_max_tries: int = 5
    packet_retention_days: int = 7
    # Forget what has gone quiet: stations, and objects and items, not heard for this many days,
    # and messages between other stations and other stations' bulletins older than this.
    # 0 = keep forever. Your own station, objects, bulletins and conversations are always kept.
    station_retention_days: int = 30
    object_retention_days: int = 7
    overheard_retention_days: int = 14
    # The heard log (which stations and places each radio hears, by month). 0 = keep forever.
    heard_retention_days: int = 0

    # Airtime estimates on the Stats page (the TNC doesn't report real airtime).
    airtime_baud: int = 1200
    airtime_txdelay_ms: int = 300

    # Offline map tiles: either an MBTiles file or a {z}/{x}/{y}.png directory.
    mbtiles_path: str = ""
    tiles_dir: str = "/tiles"

    # Save tiles viewed on the map while online (into tiles_dir/cache/).
    tile_autocache: bool = True
    # When you view an area, also save it with a margin and this many deeper zoom
    # levels in the background (0 = just a margin at the current zoom, -1 = off).
    tile_prefetch_depth: int = 2
    # Optional extra tile source you're licensed to download from, e.g.
    # https://tiles.example.com/{z}/{x}/{y}.png
    tile_custom_url: str = ""
    tile_custom_name: str = "Custom tiles"
    tile_custom_attribution: str = ""
    tile_custom_maxzoom: int = 17

    # The read-only API for other programs, /api/v1. Empty key = no key needed.
    api_key: str = ""
    # Web pages on other sites that may read /api/v1 from a browser: origins separated by
    # commas (https://dash.example.org), or * for any. Empty = none.
    api_cors_origins: str = ""

    # Add-ons to switch on, by name, separated by commas (see docs/plugins.md), e.g. "telegram".
    # Each plugin reads its own settings from variables named <PLUGIN>_<SETTING>.
    plugins: str = ""
    # Folder of your own plugins, loaded next to the built-in ones.
    plugins_dir: str = "plugins"

    map_default_lat: float = 39.8
    map_default_lon: float = -98.6
    map_default_zoom: float = 4.0

    @property
    def mycall_normalized(self) -> str:
        return self.mycall.strip().upper()

    @property
    def tx_enabled(self) -> bool:
        return self.mycall_normalized.split("-")[0] not in ("", "N0CALL", "NOCALL")


@lru_cache
def get_settings() -> Settings:
    return Settings()
