"""A radio's heat map as a picture.

Everywhere one radio has heard from, drawn the way the map page's Heat map view draws it
(``_drawHeat`` in app/static/js/map.js), so a picture from here and the page look alike: each
square heard is a soft spot, spots build up where they are close together and where more packets
came from, and what has built up at each point is then given its colour.

``render`` is plain drawing and is meant to run in a thread.  ``picture`` gathers what it needs
(the squares, a view that fits them, the map tiles) and calls it.
"""

from __future__ import annotations

import asyncio
import io
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import heard
from app.services.tilecache import MAX_LAT, TileManager

TILE = 256
MIN_SIZE, MAX_SIZE, DEFAULT_SIZE = 200, 2048, (1200, 800)
FIT_MAX_ZOOM = 13  # a single square heard is shown with its surroundings, not filling the picture
TILES_AT_ONCE = 8
TILE_FALLBACK = 3  # a missing map tile is filled from one up to this many zooms further out

Cell = Sequence[int | None]  # [row, column, heard, missed, last heard]: see heard.cells
Tiles = Mapping[tuple[int, int], tuple[bytes, int]]  # by column and row: the tile, and how many zooms out
Stop = tuple[float, str, float]  # how much, colour, how solid

# The same as HEAT_STOPS and HEAT_STOPS_DARK in map.js.  Little is nearly clear, so the map shows
# through; a lot is the far end of the ramp (darker on a light map, lighter on a dark one).
HEAT_STOPS: tuple[Stop, ...] = (
    (0, "#e9b4ec", 0),
    (0.12, "#e3a3e7", 0.5),
    (0.4, "#bb50c3", 0.8),
    (0.7, "#93239d", 0.9),
    (1, "#3d0643", 0.96),
)
HEAT_STOPS_DARK: tuple[Stop, ...] = (
    (0, "#7a1787", 0),
    (0.12, "#96229f", 0.55),
    (0.4, "#c341d0", 0.82),
    (0.68, "#e889f0", 0.9),
    (0.88, "#f8cdfa", 0.95),
    (1, "#ffffff", 0.98),
)
# How a spot fades from its middle to its edge (how far out, how solid): heatSpot in map.js.
SPOT_FALL = ((0, 1), (0.15, 0.92), (0.3, 0.72), (0.45, 0.48), (0.6, 0.27), (0.75, 0.12), (0.9, 0.03), (1, 0))
SPOT_MIN_PX = 26  # a spot is never too small to see
SPOT_REACH = 1.6  # and spreads a little past its own square
SQUARE_MIN_PX = 4  # squares are merged until one is this wide: the spots blur them together
WEAKEST = 0.42  # one packet still shows
LEVELS = 64

MAP_EMPTY = (230, 237, 242)  # where there is no map tile: the page's --map-bg
DIM = {True: (6, 9, 14), False: (255, 255, 255)}  # the map is quietened under the heat, as on the page
DIM_BY = 0.55
PANEL = {True: (22, 28, 36, 236), False: (255, 255, 255, 236)}
INK = {True: (230, 233, 238), False: (26, 32, 44)}
MUTED = {True: (160, 170, 184), False: (90, 100, 114)}
HALO = {True: (15, 20, 27), False: (255, 255, 255)}


# ------------------------------------------------------------------ the view
def _world(lon: float, lat: float, zoom: int) -> tuple[float, float]:
    """Where a place is on the whole map at this zoom, in pixels (lonLatToWorld in map.js)."""
    size = TILE * 2**zoom
    sin = math.sin(math.radians(max(-MAX_LAT, min(MAX_LAT, lat))))
    return (lon + 180) / 360 * size, (0.5 - math.log((1 + sin) / (1 - sin)) / (4 * math.pi)) * size


def _lonlat(x: float, y: float, zoom: int) -> tuple[float, float]:
    size = TILE * 2**zoom
    return x / size * 360 - 180, math.degrees(math.atan(math.sinh(math.pi - 2 * math.pi * y / size)))


@dataclass(frozen=True)
class View:
    """What the picture shows: its middle, a whole map zoom, and its size in pixels."""

    lon: float
    lat: float
    zoom: int
    width: int
    height: int

    def _corner(self) -> tuple[float, float]:
        x, y = _world(self.lon, self.lat, self.zoom)
        return x - self.width / 2, y - self.height / 2

    def screen(self, lon: float, lat: float) -> tuple[float, float]:
        left, top = self._corner()
        x, y = _world(lon, lat, self.zoom)
        return x - left, y - top

    def bounds(self, margin: float = 0) -> tuple[float, float, float, float]:
        """West, south, east, north of the picture, with ``margin`` pixels more on every side."""
        left, top = self._corner()
        west, north = _lonlat(left - margin, top - margin, self.zoom)
        east, south = _lonlat(left + self.width + margin, top + self.height + margin, self.zoom)
        return max(-180.0, west), max(-90.0, south), min(180.0, east), min(90.0, north)

    def tiles(self) -> list[tuple[int, int, int, int]]:
        """Each map tile in the picture: its column and row, and where its corner goes."""
        left, top = self._corner()
        n = 2**self.zoom
        rows = range(
            max(0, math.floor(top / TILE)), min(n - 1, math.floor((top + self.height - 1) / TILE)) + 1
        )
        cols = range(math.floor(left / TILE), math.floor((left + self.width - 1) / TILE) + 1)
        return [
            (tx % n, ty, math.floor(tx * TILE - left + 0.5), math.floor(ty * TILE - top + 0.5))
            for ty in rows
            for tx in cols
        ]

    def copies(self, x: float, reach: float) -> list[float]:
        """Every place across the picture that a point at ``x`` shows, something ``reach`` pixels
        wide still counting: more than one only when zoomed out so far that the map repeats."""
        world = TILE * (1 << self.zoom)
        first = x - world * math.floor((x + reach) / world)
        return [first + world * k for k in range(math.ceil((self.width + reach - first) / world))]

    @property
    def square_px(self) -> float:
        """How wide one of the heard log's smallest squares is in this picture."""
        return TILE * (1 << self.zoom) / (360 * heard.CELLS_PER_DEGREE)


def fit(
    bounds: tuple[float, float, float, float], width: int, height: int, max_zoom: int, margin: float = 0.12
) -> View:
    """The closest whole zoom at which an area (west, south, east, north) fits the picture,
    leaving ``margin`` of each side free."""
    west, south, east, north = bounds
    zoom = max_zoom
    while zoom > 1:
        (x0, y0), (x1, y1) = _world(west, north, zoom), _world(east, south, zoom)
        if x1 - x0 <= width * (1 - 2 * margin) and y1 - y0 <= height * (1 - 2 * margin):
            break
        zoom -= 1
    (x0, y0), (x1, y1) = _world(west, north, zoom), _world(east, south, zoom)
    lon, lat = _lonlat((x0 + x1) / 2, (y0 + y1) / 2, zoom)
    return View(lon, lat, zoom, width, height)


# ------------------------------------------------------------------- drawing
def _rgb(colour: str) -> tuple[int, int, int]:
    return int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16)


def _between(stops: Sequence[tuple[float, ...]], at: float) -> list[float]:
    """The values at ``at`` on a line drawn through ``stops`` (each: where, then its values)."""
    j = next((k for k, stop in enumerate(stops) if stop[0] >= at), len(stops) - 1) or 1
    a, b = stops[j - 1], stops[j]
    f = (at - a[0]) / ((b[0] - a[0]) or 1)
    return [a[i] + (b[i] - a[i]) * f for i in range(1, len(a))]


@lru_cache(maxsize=2)
def palette(dark: bool) -> tuple[list[int], list[int], list[int], list[int]]:
    """Red, green, blue and solidity for each of the 256 strengths a point can have."""
    stops = [
        (at, *_rgb(colour), solid * 255) for at, colour, solid in (HEAT_STOPS_DARK if dark else HEAT_STOPS)
    ]
    bands: tuple[list[int], list[int], list[int], list[int]] = ([], [], [], [])
    for strength in range(256):
        for band, value in zip(bands, _between(stops, strength / 255), strict=True):
            band.append(round(value))
    return bands


@lru_cache(maxsize=1)
def _spot_master() -> Image.Image:
    """One place heard, as a round spot 256 px across: solid in the middle, gone at the edge."""
    n = 256
    data = bytearray(n * n)
    for y in range(n):
        for x in range(n):
            out = math.hypot(x + 0.5 - n / 2, y + 0.5 - n / 2) / (n / 2)
            data[y * n + x] = round(255 * _between(SPOT_FALL, out)[0]) if out < 1 else 0
    return Image.frombytes("L", (n, n), bytes(data))


def _spot_make(radius: int, level: int) -> Image.Image:
    spot = _spot_master().resize((radius * 2, radius * 2), Image.Resampling.BILINEAR)
    return spot.point([round(v * level / (LEVELS - 1)) for v in range(256)])


_spot_kept = lru_cache(maxsize=256)(_spot_make)


def _spot(radius: int, level: int) -> Image.Image:
    """A spot of this radius at one of ``LEVELS`` strengths.  The usual small ones are kept; a
    big one (zoomed right in, where only a few fit the picture) is made each time."""
    return _spot_kept(radius, level) if radius <= 128 else _spot_make(radius, level)


def heat(view: View, cells: Sequence[Cell], size_deg: float, dark: bool) -> Image.Image:
    """The heat alone, on a clear background, the size of the picture."""
    built = Image.new("L", (view.width, view.height), 0)
    spots = [(c[0] or 0, c[1] or 0, c[2] or 0) for c in cells if c[2]]
    if spots:
        top = math.log1p(max(n for _, _, n in spots))
        (x0, _), (x1, _) = view.screen(-180, 0), view.screen(-180 + size_deg, 0)
        radius = round(max(SPOT_MIN_PX, (x1 - x0) * SPOT_REACH))
        for row, col, n in spots:
            west, south = col * size_deg - 180, row * size_deg - 90
            (xa, ya), (xb, yb) = view.screen(west, south), view.screen(west + size_deg, south + size_deg)
            strength = WEAKEST + (1 - WEAKEST) * math.log1p(n) / top
            spot = _spot(radius, round(strength * (LEVELS - 1)))
            upper = round((ya + yb) / 2) - radius
            for x in view.copies((xa + xb) / 2, radius):
                left = round(x) - radius
                box = (
                    max(0, left),
                    max(0, upper),
                    min(view.width, left + radius * 2),
                    min(view.height, upper + radius * 2),
                )
                if box[0] >= box[2] or box[1] >= box[3]:
                    continue
                part = spot.crop((box[0] - left, box[1] - upper, box[2] - left, box[3] - upper))
                # Screen is how see-through layers add up: two half-solid spots make three quarters.
                built.paste(ImageChops.screen(built.crop(box), part), box)
    return Image.merge("RGBA", [built.point(band) for band in palette(dark)])


@lru_cache(maxsize=1)
def _dark_map() -> ImageFilter.Color3DLUT:
    """The page's Dark map look (``_shade`` in map.js): lightness turned over with the hue kept,
    colours muted a little, kept off pure black and tinted towards the app's dark blue."""

    def shade(r: float, g: float, b: float) -> tuple[float, float, float]:
        flip = 1 - max(r, g, b) - min(r, g, b)
        grey = (r + g + b) / 3 + flip

        def one(base: int, c: float) -> float:
            return min(1.0, max(0.0, base / 255 + (grey + (c + flip - grey) * 0.75) * 0.80))

        return one(20, r), one(25, g), one(33, b)

    return ImageFilter.Color3DLUT.generate(33, shade)


def backdrop(view: View, tiles: Tiles, dark: bool, flip: bool = True) -> Image.Image:
    """The map under the heat: its tiles, turned dark if asked (``flip=False`` for a map that is
    dark already, such as a photograph), then quietened so the heat stands out."""
    img = Image.new("RGB", (view.width, view.height), MAP_EMPTY)
    opened: dict[int, Image.Image | None] = {}  # one tile from further out fills several places
    for tx, ty, x, y in view.tiles():
        data, out = tiles.get((tx, ty)) or (b"", 0)
        if not data:
            continue
        if id(data) not in opened:
            try:
                opened[id(data)] = Image.open(io.BytesIO(data)).convert("RGB")
            except (OSError, ValueError):  # not a picture after all: leave the gap
                opened[id(data)] = None
        tile = opened[id(data)]
        if tile is None:
            continue
        if out:
            # It covers 2**out tiles each way: take the part that belongs here.
            n, (w, h) = 2**out, tile.size
            col, row = tx % n, ty % n
            tile = tile.crop((col * w // n, row * h // n, (col + 1) * w // n, (row + 1) * h // n))
        if tile.size != (TILE, TILE):
            tile = tile.resize((TILE, TILE), Image.Resampling.BICUBIC)
        img.paste(tile, (x, y))
    if dark and flip:
        img = img.filter(_dark_map())
    return Image.blend(img, Image.new("RGB", img.size, DIM[dark]), DIM_BY)


@dataclass(frozen=True)
class Labels:
    """What is written on the picture.  Empty text is left out."""

    title: str = ""  # over the scale, e.g. "VHF: everything ever heard"
    credit: str = ""  # who the map is from
    home: tuple[float, float, str] | None = None  # your own station: lon, lat, callsign
    note: str = ""  # across the middle, when there is nothing to show


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    return ImageFont.load_default(size)


def _annotate(img: Image.Image, view: View, labels: Labels, dark: bool) -> Image.Image:
    over = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(over)
    ink, halo, font, small = INK[dark], HALO[dark], _font(13), _font(11)

    def write(x: float, y: float, text: str, face: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> None:
        draw.text((x, y), text, font=face, fill=ink, stroke_width=2, stroke_fill=halo)

    if labels.home is not None:
        x0, y = view.screen(labels.home[0], labels.home[1])
        for x in view.copies(x0, 20) if -20 <= y <= view.height + 20 else ():
            draw.ellipse((x - 6, y - 6, x + 6, y + 6), fill=halo, outline=ink, width=2)
            draw.ellipse((x - 2, y - 2, x + 2, y + 2), fill=ink)
            write(x + 11, y - 8, labels.home[2], font)
    if labels.note:
        wide = draw.textlength(labels.note, font=font)
        # Just under the middle, where your own station is when there is nothing else to fit.
        write((view.width - wide) / 2, view.height / 2 + 16, labels.note, font)
    if labels.credit:
        wide = draw.textlength(labels.credit, font=small)
        write(view.width - wide - 10, view.height - 20, labels.credit, small)
    if labels.title:
        # The scale: a panel in the corner, like the legend on the page.
        less, more, bar = "fewer packets", "more", 130
        gap, pad = 6, 8
        row = draw.textlength(less, font=small) + gap + bar + gap + draw.textlength(more, font=small)
        wide = max(row, draw.textlength(labels.title, font=font)) + pad * 2
        left, top = 10, view.height - 10 - 48
        draw.rounded_rectangle((left, top, left + wide, top + 48), radius=6, fill=PANEL[dark])
        draw.text((left + pad, top + 6), labels.title, font=font, fill=ink)
        draw.text((left + pad, top + 27), less, font=small, fill=MUTED[dark])
        x = left + pad + draw.textlength(less, font=small) + gap
        ramp = Image.frombytes("L", (256, 1), bytes(range(256))).resize((bar, 10), Image.Resampling.BILINEAR)
        colours = Image.merge("RGBA", [ramp.point(band) for band in palette(dark)])
        over.alpha_composite(colours, (round(x), top + 29))
        draw.rectangle((round(x) - 1, top + 28, round(x) + bar, top + 39), outline=MUTED[dark])
        draw.text((x + bar + gap, top + 27), more, font=small, fill=MUTED[dark])
    return Image.alpha_composite(img, over)


def render(
    view: View,
    cells: Sequence[Cell],
    size_deg: float,
    *,
    dark: bool = True,
    tiles: Tiles | None = None,
    labels: Labels | None = None,
    flip: bool = True,
) -> bytes:
    """The heat map as a PNG.  With ``tiles`` (even none found) it is drawn over the map; with
    ``tiles=None`` the background is left clear, for laying over something else."""
    glow = heat(view, cells, size_deg, dark)
    if tiles is None:
        img = glow
    else:
        img = Image.alpha_composite(backdrop(view, tiles, dark, flip).convert("RGBA"), glow)
    if labels is not None:
        img = _annotate(img, view, labels, dark)
    out = io.BytesIO()
    (img if tiles is None else img.convert("RGB")).save(out, "PNG")
    return out.getvalue()


# ----------------------------------------------------------------- gathering
async def picture(
    s: AsyncSession,
    tiles: TileManager,
    *,
    conn: str,
    name: str,
    range_km: float,
    me: tuple[float, float] | None,
    mycall: str,
    now: datetime,
    width: int = DEFAULT_SIZE[0],
    height: int = DEFAULT_SIZE[1],
    area: tuple[float, float, float, float] | None = None,
    centre: tuple[float, float] | None = None,
    zoom: int | None = None,
    months: int = 0,
    layer: str | None = None,
    dark: bool = True,
    legend: bool = True,
    home: bool = True,
) -> bytes:
    """One radio's heat map as a PNG.

    The view is ``centre`` (lat, lon) at ``zoom``, or ``area`` (west, south, east, north), or,
    with neither, everything the radio has heard together with your own position.  ``layer`` is
    the map to draw it over (None: a clear background).  ``months`` is how far back to look,
    0 for everything kept.
    """
    provider = tiles.providers.get(layer or "")
    max_zoom = provider.maxzoom if provider is not None else 16
    if layer == "local":
        max_zoom = min(max_zoom, tiles.local.maxzoom + TILE_FALLBACK)

    async def squares(step: int, bounds: tuple[float, float, float, float]) -> dict[str, Any]:
        return await heard.cells(
            s, conn=conn, months=months, step=step, bounds=bounds, now=now, me=me, range_km=range_km
        )

    if centre is not None:
        view = View(centre[1], centre[0], min(zoom or 10, max_zoom), width, height)
    elif area is not None:
        view = fit(area, width, height, max_zoom, margin=0)
    else:
        # Look at everything coarsely first, to find where it is.
        coarse = await squares(10, (-180, -90, 180, 90))
        size = float(coarse["size_deg"])
        found = [c for c in coarse["cells"] if c[2]]
        lons = [c[1] * size - 180 for c in found] + [(c[1] + 1) * size - 180 for c in found]
        lats = [c[0] * size - 90 for c in found] + [(c[0] + 1) * size - 90 for c in found]
        if me is not None:
            lats.append(me[0])
            lons.append(me[1])
        if found:
            view = fit(
                (min(lons), min(lats), max(lons), max(lats)), width, height, min(max_zoom, FIT_MAX_ZOOM)
            )
        elif me is not None:
            view = View(me[1], me[0], min(9, max_zoom), width, height)
        else:
            view = View(0, 20, 2, width, height)

    step = next((n for n in heard.STEPS if n * view.square_px >= SQUARE_MIN_PX), heard.STEPS[-1])
    reach = max(SPOT_MIN_PX, step * view.square_px * SPOT_REACH) + step * view.square_px
    data = await squares(step, view.bounds(margin=reach))
    cells: list[Cell] = data["cells"]

    images: dict[tuple[int, int], tuple[bytes, int]] | None = None
    if layer is not None:
        gate = asyncio.Semaphore(TILES_AT_ONCE)
        asked: dict[tuple[int, int, int], asyncio.Task[bytes | None]] = {}

        async def fetch(z: int, x: int, y: int) -> bytes | None:
            async with gate:
                got = await tiles.get_tile(layer, z, x, y)
            return got[0] if got else None

        async def one(tx: int, ty: int) -> tuple[bytes, int] | None:
            # The tile itself, or failing that the one further out that covers it (asked for once).
            for out in range(min(TILE_FALLBACK, view.zoom) + 1):
                key = (view.zoom - out, tx >> out, ty >> out)
                if key not in asked:
                    asked[key] = asyncio.create_task(fetch(*key))
                data = await asked[key]
                if data:
                    return data, out
            return None

        wanted = sorted({(tx, ty) for tx, ty, _, _ in view.tiles()})
        got = await asyncio.gather(*(one(*key) for key in wanted))
        images = {key: tile for key, tile in zip(wanted, got, strict=True) if tile is not None}

    period = "everything ever heard" if months <= 0 else f"heard in the last {months} months"
    if months == 1:
        period = "heard this month"
    labels = Labels(
        title=f"{name}: {period}" if legend else "",
        credit=(provider.attribution if provider is not None else "") if legend else "",
        home=(me[1], me[0], mycall) if home and me is not None else None,
        note="" if not legend or any(c[2] for c in cells) else "Nothing heard here yet",
    )
    # A photograph is dark already and looks wrong turned over (the page leaves it alone too),
    # so on the dark theme it is only dimmed.
    flip = "imagery" not in (layer or "")
    return await asyncio.to_thread(
        render, view, cells, float(data["size_deg"]), dark=dark, tiles=images, labels=labels, flip=flip
    )
