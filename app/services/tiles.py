"""Serve offline raster map tiles from an MBTiles file or a z/x/y directory."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

_EXT_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_FORMAT_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}


class TileSource:
    def __init__(self, mbtiles_path: str = "", tiles_dir: str = "") -> None:
        self.kind: str | None = None
        self.minzoom = 0
        self.maxzoom = 18
        self._mbtiles: Path | None = None
        self._dir: Path | None = None
        self._mime = "image/png"
        self._local = threading.local()

        if mbtiles_path and Path(mbtiles_path).is_file():
            self._mbtiles = Path(mbtiles_path)
            self.kind = "mbtiles"
            self._read_metadata()
        elif tiles_dir and Path(tiles_dir).is_dir():
            zooms = [int(p.name) for p in Path(tiles_dir).iterdir() if p.is_dir() and p.name.isdigit()]
            if zooms:
                self._dir = Path(tiles_dir)
                self.kind = "dir"
                self.minzoom, self.maxzoom = min(zooms), max(zooms)

    def _conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            assert self._mbtiles is not None
            conn = sqlite3.connect(f"file:{self._mbtiles}?mode=ro", uri=True, check_same_thread=False)
            self._local.conn = conn
        return conn

    def _read_metadata(self) -> None:
        meta = dict(self._conn().execute("SELECT name, value FROM metadata").fetchall())
        fmt = str(meta.get("format", "png")).lower()
        if fmt not in _FORMAT_TYPES:
            # Vector (pbf) tiles need a renderer; only raster is supported.
            self.kind = None
            return
        self._mime = _FORMAT_TYPES[fmt]
        self.minzoom = int(meta.get("minzoom", 0))
        self.maxzoom = int(meta.get("maxzoom", 18))

    def get(self, z: int, x: int, y: int) -> tuple[bytes, str] | None:
        """Blocking; call from a worker thread."""
        if self.kind == "mbtiles":
            tms_y = (1 << z) - 1 - y
            row = (
                self._conn()
                .execute(
                    "SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?",
                    (z, x, tms_y),
                )
                .fetchone()
            )
            return (bytes(row[0]), self._mime) if row else None
        if self.kind == "dir" and self._dir is not None:
            for ext, mime in _EXT_TYPES.items():
                p = self._dir / str(z) / str(x) / f"{y}{ext}"
                if p.is_file():
                    return p.read_bytes(), mime
        return None
