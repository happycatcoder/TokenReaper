from . import Task

README = '''# maptiles

A small web-mercator tile server. Zoom `z` has 2^z columns (x, west to east) and 2^z rows (y, north to south).

## Behaviour

- `geo.lonlat_to_tile(lon, lat, z)` returns the `(x, y)` of the tile holding the point. Longitudes wrap around: any
  longitude is valid, and 180 is the same meridian as -180. Latitudes beyond 85.05112878 north or south are treated
  as that limit.
- `area.tiles_for_bbox(west, south, east, north, z)` returns every tile that overlaps the box with a positive area,
  each once, as a list sorted by (x, y). A tile that the box only touches along an edge is not included. A box whose
  west edge is greater than its east edge crosses the date line. A box from -180 to 180 is the whole world.
- `server.TileServer(capacity)` renders tiles on demand. `tile(z, x, y, style)` returns the rendered tile and
  `renders` counts how often the renderer ran. `set_style(name, colours)` defines or redefines a style.
- A tile returned by the server always shows the style as it is now.
- A style may be based on another (`set_style(name, colours, base="day")`): it takes the colours of the base as they
  are at that moment, with its own laid over them. Defining it does not change the base.
- The cache holds at most `capacity` tiles and drops the least recently used one; reading a tile is a use.
'''

GEO = '''"""Web mercator."""
import math

MAX_LAT = 85.05112878  # the latitude where the mercator square ends


def fx(lon, n):
    """Longitude as a fractional column."""
    return (lon + 180.0) / 360.0 * n


def fy(lat, n):
    """Latitude as a fractional row."""
    return (1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n


def lonlat_to_tile(lon, lat, z):
    n = 1 << z
    return int(fx(lon, n)), int(fy(lat, n))
'''

AREA = '''"""Which tiles cover a box."""
from .geo import lonlat_to_tile


def tiles_for_bbox(west, south, east, north, z):
    x0, y0 = lonlat_to_tile(west, north, z)
    x1, y1 = lonlat_to_tile(east, south, z)
    # half-open ranges, so a box ending on a tile edge does not pull in the neighbour
    return [(x, y) for x in range(x0, x1) for y in range(y0, y1)]
'''

CACHE = '''"""Rendered tiles."""
from collections import OrderedDict


def key(z, x, y, style):
    """Tiles are keyed by position only: the geometry of a tile does not depend on how it is presented."""
    return (z, x, y)


class Cache:
    def __init__(self, capacity):
        self.capacity, self.items = capacity, OrderedDict()

    def get(self, k):
        return self.items.get(k)

    def put(self, k, v):
        self.items[k] = v
        while len(self.items) > self.capacity:
            self.items.popitem(last=False)

    def clear(self):
        self.items.clear()
'''

STYLES = '''"""Named colour sets."""

DEFAULTS = {"day": {"water": "#9cf", "land": "#efe", "road": "#fff"},
            "night": {"water": "#013", "land": "#111", "road": "#444"}}


class Styles:
    def __init__(self):
        self.styles = {k: dict(v) for k, v in DEFAULTS.items()}

    def define(self, name, colours, base=None):
        merged = self.styles[base] if base else {}
        merged.update(colours)
        self.styles[name] = merged

    def get(self, name):
        return self.styles[name]
'''

RENDER = '''"""Stand-in renderer: what a tile would be painted with."""


def render(z, x, y, colours):
    return {"tile": (z, x, y), "colours": dict(colours)}
'''

SERVER = '''"""The server."""
from .cache import Cache, key
from .render import render
from .styles import Styles


class TileServer:
    def __init__(self, capacity=256):
        self.cache, self.styles, self.renders = Cache(capacity), Styles(), 0

    def set_style(self, name, colours, base=None):
        self.styles.define(name, colours, base)

    def tile(self, z, x, y, style="day"):
        k = key(z, x, y, style)
        hit = self.cache.get(k)
        if hit is None:
            self.renders += 1
            hit = render(z, x, y, self.styles.get(style))
            self.cache.put(k, hit)
        return hit
'''

files = {"README.md": README, "maptiles/__init__.py": "", "maptiles/geo.py": GEO, "maptiles/area.py": AREA,
         "maptiles/cache.py": CACHE, "maptiles/styles.py": STYLES, "maptiles/render.py": RENDER, "maptiles/server.py": SERVER,
         "tests/test_maptiles.py": '''import unittest

from maptiles.geo import lonlat_to_tile
from maptiles.server import TileServer


class T(unittest.TestCase):
    def test_point(self):
        self.assertEqual(lonlat_to_tile(10.0, 50.0, 4), (8, 5))

    def test_cached(self):
        s = TileServer()
        s.tile(1, 0, 0)
        s.tile(1, 0, 0)
        self.assertEqual(s.renders, 1)
'''}

ref = {
    "maptiles/geo.py": GEO.replace('''    return int(fx(lon, n)), int(fy(lat, n))''', '''    x = math.floor(fx((lon + 180.0) % 360.0 - 180.0, n)) % n
    y = math.floor(fy(max(-MAX_LAT, min(MAX_LAT, lat)), n))
    return x, max(0, min(n - 1, y))'''),
    "maptiles/area.py": '''"""Which tiles cover a box."""
import math

from .geo import MAX_LAT, fx, fy


def tiles_for_bbox(west, south, east, north, z):
    n = 1 << z
    if not (west == -180 and east == 180):
        west, east = (west + 180) % 360 - 180, (east + 180) % 360 - 180
    spans = [(west, east)] if west <= east else [(west, 180), (-180, east)]
    south, north = max(south, -MAX_LAT), min(north, MAX_LAT)
    if south >= north:
        return []
    y0 = max(0, math.floor(fy(north, n)))
    y1 = min(n - 1, math.ceil(fy(south, n)) - 1)
    xs = set()
    for a, b in spans:
        if a < b:
            xs.update(range(max(0, math.floor(fx(a, n))), min(n - 1, math.ceil(fx(b, n)) - 1) + 1))
    return [(x, y) for x in sorted(xs) for y in range(y0, y1 + 1)]
''',
    "maptiles/cache.py": CACHE.replace('''    """Tiles are keyed by position only: the geometry of a tile does not depend on how it is presented."""
    return (z, x, y)''', '''    """A rendered tile holds its colours, so the style is part of the key."""
    return (z, x, y, style)''').replace('''    def get(self, k):
        return self.items.get(k)''', '''    def get(self, k):
        if k in self.items:
            self.items.move_to_end(k)
        return self.items.get(k)'''),
    "maptiles/styles.py": STYLES.replace("merged = self.styles[base] if base else {}", "merged = dict(self.styles[base]) if base else {}"),
    "maptiles/server.py": SERVER.replace('''        self.styles.define(name, colours, base)''', '''        self.styles.define(name, colours, base)
        self.cache.clear()'''),
}

T = Task("repair_tiles", "map tiles", '''Users of the map server in this folder report:
- Around the date line and near the poles things break: points give tiles that do not exist, and exports of an area around Fiji come out empty.
- Exported areas are often missing their last row or column of tiles.
- After a designer changes a style, or when switching between day and night, the map still shows the old colours, and sometimes the day map takes on colours of another style.
- The busiest tiles keep being rendered again although the cache is large enough for them.
Find and fix the causes. README.md says how it should behave.''', files, ref,
         [("whole_world", "maptiles/area.py", "    if not (west == -180 and east == 180):\n        west,",
           "    if True:\n        west,"),
          ("point_date_line", "maptiles/geo.py", "math.floor(fx((lon + 180.0) % 360.0 - 180.0, n)) % n",
           "min(n - 1, math.floor(fx(lon, n)))"),
          ("touching_edge_excluded", "maptiles/area.py", "min(n - 1, math.ceil(fx(b, n)) - 1) + 1", "min(n - 1, math.floor(fx(b, n))) + 1"),
          ("redefined_style_shows", "maptiles/server.py", "\n        self.cache.clear()", ""),
          ("base_style_unchanged", "maptiles/styles.py", "dict(self.styles[base])", "self.styles[base]"),
          ("reading_is_a_use", "maptiles/cache.py", "            self.items.move_to_end(k)", "            pass")])


def point(lon, lat, z=3):
    from maptiles.geo import lonlat_to_tile
    return lonlat_to_tile(lon, lat, z)


def box(w, s, e, n, z=2):
    from maptiles.area import tiles_for_bbox
    return tiles_for_bbox(w, s, e, n, z)


def server(cap=256):
    from maptiles.server import TileServer
    return TileServer(cap)


def grid(xs, ys):
    return [(x, y) for x in xs for y in ys]


@T.check("Longitudes wrap around: any longitude is valid, and 180 is the same meridian as -180.")
def point_date_line():
    assert point(180, 0) == (0, 4) and point(190, 0) == (0, 4) and point(-190, 0) == (7, 4)


@T.check("Latitudes beyond 85.05112878 north or south are treated as that limit.")
def point_poles():
    assert point(0, 90) == (4, 0) and point(0, -90) == (4, 7) and point(0, 89) == (4, 0)


@T.check("returns every tile that overlaps the box with a positive area")
def last_row_and_column():
    assert box(-135, -45, 45, 45) == grid((0, 1, 2), (1, 2))
    assert box(10, 10, 11, 11) == [(2, 1)]


@T.check("A tile that the box only touches along an edge is not included.")
def touching_edge_excluded():
    assert box(-90, 0, 90, 45) == grid((1, 2), (1,))


@T.check("west edge is greater than its east edge crosses the date line.")
def box_across_date_line():
    assert box(170, -20, -170, -10, 3) == [(0, 4), (7, 4)]


@T.check("A box from -180 to 180 is the whole world.")
def whole_world():
    assert box(-180, -90, 180, 90, 1) == grid((0, 1), (0, 1))


@T.check("each once, as a list sorted by (x, y).")
def each_tile_once():
    got = box(10, 10, 5, 20, 1)  # crosses the date line and goes nearly all the way round
    assert got == sorted(set(got)) == grid((0, 1), (0,))


@T.check("A tile returned by the server always shows the style as it is now.")
def switch_style_shows():
    s = server()
    day, night = s.tile(1, 0, 0, "day"), s.tile(1, 0, 0, "night")
    assert day["colours"]["water"] == "#9cf" and night["colours"]["water"] == "#013"


@T.check("`set_style(name, colours)` defines or redefines a style.")
def redefined_style_shows():
    s = server()
    s.set_style("x", {"water": "#111"})
    s.tile(1, 0, 0, "x")
    s.set_style("x", {"water": "#222"})
    assert s.tile(1, 0, 0, "x")["colours"] == {"water": "#222"}


@T.check("Defining it does not change the base.")
def base_style_unchanged():
    s = server()
    s.set_style("dusk", {"water": "#456"}, base="day")
    assert s.tile(1, 0, 0, "dusk")["colours"] == {"water": "#456", "land": "#efe", "road": "#fff"}
    assert s.tile(1, 0, 0, "day")["colours"]["water"] == "#9cf"


@T.check("reading a tile is a use.")
def reading_is_a_use():
    s = server(2)
    for x in (0, 1, 0, 2, 0):
        s.tile(3, x, 0)
    assert s.renders == 3


@T.check("The cache holds at most `capacity` tiles")
def capacity_respected():
    s = server(2)
    for x in (0, 1, 2, 0):
        s.tile(3, x, 0)
    assert s.renders == 4
