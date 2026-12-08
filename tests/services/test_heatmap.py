import io

import pytest
from PIL import Image

from app.services import heard, heatmap
from app.services.heatmap import Labels, View, fit, palette, render

SIZE = 1 / heard.CELLS_PER_DEGREE
ROW, COL = heard.cell_of(40.055, -74.995)  # the square from 40.05 N, 75.00 W to 40.06 N, 74.99 W
MIDDLE = (COL * SIZE - 180 + SIZE / 2, ROW * SIZE - 90 + SIZE / 2)  # lon, lat


def opened(data: bytes) -> Image.Image:
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


def tile(colour: tuple[int, int, int], quarter: tuple[int, int, int] | None = None) -> bytes:
    """A map tile of one colour; ``quarter`` gives its top-left quarter another."""
    img = Image.new("RGB", (256, 256), colour)
    if quarter:
        img.paste(quarter, (0, 0, 128, 128))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def test_a_view_knows_where_places_are() -> None:
    view = View(-75.0, 40.0, 10, 800, 600)
    assert view.screen(-75.0, 40.0) == pytest.approx((400, 300))
    west, south, east, north = view.bounds()
    assert west < -75 < east and south < 40 < north
    assert view.screen(west, north) == pytest.approx((0, 0), abs=1e-6)
    assert view.screen(east, south) == pytest.approx((800, 600), abs=1e-6)
    wider = view.bounds(margin=50)
    assert wider[0] < west and wider[1] < south and wider[2] > east and wider[3] > north
    # One of the heard log's squares is 0.01 degrees: at zoom 10 that is 7.3 px across.
    assert view.square_px == pytest.approx(256 * 2**10 / 36000)


def test_tiles_cover_the_picture() -> None:
    view = View(-75.0, 40.0, 10, 800, 600)
    tiles = view.tiles()
    assert len(tiles) == len({(tx, ty) for tx, ty, _, _ in tiles})
    assert min(x for _, _, x, _ in tiles) <= 0 and max(x for _, _, x, _ in tiles) + 256 >= 800
    assert min(y for _, _, _, y in tiles) <= 0 and max(y for _, _, _, y in tiles) + 256 >= 600
    assert all(0 <= tx < 1024 and 0 <= ty < 1024 for tx, ty, _, _ in tiles)
    # Zoomed right out the picture is wider than the world: the map repeats sideways, not up and down.
    world = View(0.0, 0.0, 1, 1200, 800).tiles()
    assert {ty for _, ty, _, _ in world} == {0, 1} and {tx for tx, _, _, _ in world} == {0, 1}
    assert len(world) > 4


def test_fit_shows_the_whole_area_as_close_as_it_can() -> None:
    area = (-76.0, 39.5, -74.0, 40.5)
    view = fit(area, 800, 600, 16)
    for lon, lat in ((area[0], area[1]), (area[2], area[3])):
        x, y = view.screen(lon, lat)
        assert 800 * 0.12 - 1 <= x <= 800 * 0.88 + 1 and 600 * 0.12 - 1 <= y <= 600 * 0.88 + 1
    closer = View(view.lon, view.lat, view.zoom + 1, 800, 600)
    (x0, y0), (x1, y1) = closer.screen(area[0], area[3]), closer.screen(area[2], area[1])
    assert x1 - x0 > 800 * 0.76 or y1 - y0 > 600 * 0.76
    # The middle of the area is the middle of the picture.
    assert view.screen(-75.0, view.lat) == pytest.approx((400, 300), abs=0.5)
    # A single place fits at any zoom, so it gets the closest allowed.
    assert fit((-75.0, 40.0, -75.0, 40.0), 800, 600, 13).zoom == 13
    assert fit((-180.0, -85.0, 180.0, 85.0), 800, 600, 16).zoom == 1


@pytest.mark.parametrize("dark", [True, False])
def test_palette_goes_from_clear_to_solid(dark: bool) -> None:
    red, green, blue, solid = palette(dark)
    assert len(red) == len(green) == len(blue) == len(solid) == 256
    assert solid[0] == 0 and solid[255] >= 240
    assert all(a <= b for a, b in zip(solid, solid[1:], strict=False))
    light = [r + g + b for r, g, b in zip(red, green, blue, strict=True)]
    # One hue from end to end: lighter with more on a dark map, darker with more on a light one.
    assert (light[255] > light[40]) is dark
    assert all(r >= g and b >= g for r, g, b in zip(red, green, blue, strict=True))


@pytest.mark.parametrize("dark", [True, False])
def test_heat_is_where_the_packets_came_from(dark: bool) -> None:
    view = View(*MIDDLE, 12, 400, 300)
    img = opened(render(view, [[ROW, COL, 9, 2, None]], SIZE, dark=dark))
    assert img.mode == "RGBA" and img.size == (400, 300)
    alpha = img.getchannel("A")
    assert alpha.getpixel((200, 150)) > 200  # the square itself
    assert alpha.getpixel((2, 2)) == 0 and alpha.getpixel((397, 297)) == 0  # away from it: clear
    # It fades away from the middle rather than stopping at an edge.
    across = [alpha.getpixel((x, 150)) for x in range(200, 260)]
    assert all(a >= b for a, b in zip(across, across[1:], strict=False)) and across[-1] == 0

    # A square where packets were only missed is no part of this picture.
    missed = opened(render(view, [[ROW, COL, 0, 5, None]], SIZE, dark=dark))
    assert missed.getchannel("A").getextrema() == (0, 0)
    assert opened(render(view, [], SIZE, dark=dark)).getchannel("A").getextrema() == (0, 0)


def test_more_packets_and_closer_squares_show_stronger() -> None:
    view = View(*MIDDLE, 12, 600, 300)
    x, y = (round(v) for v in view.screen(*MIDDLE))
    # Two squares 0.07 degrees (about 200 px) apart: one heard once, one 500 times.
    quiet, busy = [ROW, COL - 3, 1, 0, None], [ROW, COL + 4, 500, 0, None]
    alpha = opened(render(view, [quiet, busy], SIZE)).getchannel("A")
    left = alpha.getpixel((round(view.screen(MIDDLE[0] - 3 * SIZE, MIDDLE[1])[0]), y))
    right = alpha.getpixel((round(view.screen(MIDDLE[0] + 4 * SIZE, MIDDLE[1])[0]), y))
    assert 0 < left < right

    # Next to each other they build up: between two neighbours is stronger than beside one alone.
    one = opened(render(view, [[ROW, COL, 3, 0, None]], SIZE)).getchannel("A")
    two = opened(render(view, [[ROW, COL, 3, 0, None], [ROW, COL + 1, 3, 0, None]], SIZE)).getchannel("A")
    edge = round(x + view.square_px / 2)
    assert two.getpixel((edge, y)) > one.getpixel((edge, y))


def test_over_a_map_the_tiles_are_quietened_and_gaps_are_filled() -> None:
    view = View(*MIDDLE, 12, 600, 400)
    places = view.tiles()
    (tx, ty, x, y), (ux, uy, x2, y2) = places[0], places[1]
    assert (ux, uy) == (tx + 1, ty)
    # The first tile is there.  The second is not, so the one from a zoom further out that covers
    # it stands in: its own part of that tile is green if it is the top-left quarter, else blue.
    tiles = {(tx, ty): (tile((255, 0, 0)), 0), (ux, uy): (tile((0, 0, 255), quarter=(0, 255, 0)), 1)}
    img = opened(render(view, [], SIZE, dark=False, tiles=tiles))
    assert img.mode == "RGB" and img.size == (600, 400)

    def at(px: int, py: int) -> tuple[int, ...]:
        return img.getpixel((max(0, px), max(0, py)))  # type: ignore[return-value]

    red = at(x + 250, y + 250)
    assert red[0] == 255 and 130 < red[1] == red[2] < 150  # red, washed towards white
    stood_in = at(x2 + 128, y2 + 250)
    want = 1 if (ux % 2, uy % 2) == (0, 0) else 2  # green or blue
    assert stood_in[want] == 255 and stood_in[0] == stood_in[3 - want] < 150
    # Where there is no tile at all the picture is the page's empty map colour, quietened too.
    empty = at(598, 398)
    assert empty not in (red, stood_in) and min(empty) > 230

    # A dark map turns the same tiles dark; a photograph is only dimmed, not turned over.
    white = {(tx, ty): (tile((255, 255, 255)), 0)}
    spot = (max(0, x + 250), max(0, y + 250))
    dark = opened(render(view, [], SIZE, dark=True, tiles=white)).getpixel(spot)
    photo = opened(render(view, [], SIZE, dark=True, tiles=white, flip=False)).getpixel(spot)
    assert max(dark) < 60 < 100 < min(photo) < max(photo) < 140  # type: ignore[arg-type]
    # A tile that is not a picture is left out, not an error.
    broken = opened(render(view, [], SIZE, dark=False, tiles={(tx, ty): (b"not a picture", 0)}))
    assert broken.getpixel((max(0, x + 250), max(0, y + 250))) == empty


def test_labels_are_drawn_on_the_picture() -> None:
    view = View(*MIDDLE, 12, 600, 400)
    cells = [[ROW, COL, 9, 0, None]]
    plain = opened(render(view, cells, SIZE, tiles={}))
    labels = Labels(title="VHF: everything ever heard", credit="Map: Test", home=(*MIDDLE, "N0TEST-1"))
    marked = opened(render(view, cells, SIZE, tiles={}, labels=labels))
    assert marked.size == plain.size and marked.tobytes() != plain.tobytes()

    def changed(box: tuple[int, int, int, int]) -> bool:
        return marked.crop(box).tobytes() != plain.crop(box).tobytes()

    assert changed((10, 342, 300, 390))  # the scale, bottom left
    assert changed((450, 370, 600, 400))  # the map's credit, bottom right
    assert changed((306, 185, 420, 215))  # the callsign beside your own station
    assert not changed((0, 0, 600, 100))  # and nothing else

    # Your own station is left off when it is outside the picture; a note goes across the middle.
    away = Labels(home=(MIDDLE[0] + 5, MIDDLE[1], "N0TEST-1"), note="Nothing heard here yet")
    noted = opened(render(view, [], SIZE, tiles={}, labels=away))
    nothing = opened(render(view, [], SIZE, tiles={}))
    assert noted.crop((200, 210, 400, 240)).tobytes() != nothing.crop((200, 210, 400, 240)).tobytes()
    assert noted.crop((0, 0, 600, 150)).tobytes() == nothing.crop((0, 0, 600, 150)).tobytes()


def test_spots_are_never_too_small_to_see() -> None:
    # Zoomed out, a merged square is a couple of pixels but its spot keeps a size that shows.
    view = View(*MIDDLE, 5, 400, 300)
    alpha = opened(render(view, [[ROW // 10, COL // 10, 4, 0, None]], 0.1)).getchannel("A")
    x, y = (round(v) for v in view.screen(COL // 10 * 0.1 - 180 + 0.05, ROW // 10 * 0.1 - 90 + 0.05))
    assert alpha.getpixel((x, y)) > 200 and alpha.getpixel((x + heatmap.SPOT_MIN_PX - 4, y)) > 0
    assert alpha.getpixel((x + heatmap.SPOT_MIN_PX + 2, y)) == 0


def test_far_out_the_heat_repeats_with_the_map() -> None:
    # At zoom 1 the world is 512 px wide, so a picture 1200 px wide shows it more than twice.
    view = View(0.0, 20.0, 1, 1200, 400)
    lon, lat = COL // 100 - 180 + 0.5, ROW // 100 - 90 + 0.5
    x, y = (round(v) for v in view.screen(lon, lat))
    assert view.copies(x, 0) == [x, x + 512] and 0 <= x < 512
    labels = Labels(home=(lon, lat, "N0TEST-1"))
    plain = opened(render(view, [[ROW // 100, COL // 100, 4, 0, None]], 1.0))
    alpha = plain.getchannel("A")
    assert alpha.getpixel((x, y)) > 200 and alpha.getpixel((x + 512, y)) > 200
    assert alpha.getpixel((x + 256, y)) == 0
    marked = opened(render(view, [[ROW // 100, COL // 100, 4, 0, None]], 1.0, labels=labels))
    for at in (x, x + 512):
        box = (at - 8, y - 8, at + 8, y + 8)
        assert marked.crop(box).tobytes() != plain.crop(box).tobytes()
    # At an everyday zoom a place is in the picture once, or not at all.
    near = View(*MIDDLE, 12, 400, 300)
    assert near.copies(200.0, 26) == [200.0] and near.copies(-10.0, 26) == [-10.0]
    assert near.copies(-100.0, 26) == [] and near.copies(500.0, 26) == []
