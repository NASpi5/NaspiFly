"""A small map of a flight: land outlines, the great-circle route, and where the plane is.

The server draws it (in a 400 x 240 box) so the phone only gets a few short SVG paths and never asks a
tile server for anything. Coastlines: Natural Earth 1:50m (public domain), built by tools/make_land.py.
"""
from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path

W, H = 400, 240
LAND_FILE = Path(__file__).parent / "data" / "land.json"


@lru_cache(maxsize=1)
def _land() -> list[tuple[list[tuple[float, float]], tuple[float, float, float, float]]]:
    rings = json.loads(LAND_FILE.read_text())["rings"]
    out = []
    for flat in rings:
        pts = list(zip(flat[0::2], flat[1::2]))
        lons, lats = [p[0] for p in pts], [p[1] for p in pts]
        out.append((pts, (min(lons), min(lats), max(lons), max(lats))))
    return out


def _vec(lat, lon):
    la, lo = math.radians(lat), math.radians(lon)
    return (math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la))


def great_circle(a: tuple[float, float], b: tuple[float, float], n: int = 64) -> list[tuple[float, float]]:
    """Points (lat, lon) along the shortest path from a to b."""
    va, vb = _vec(*a), _vec(*b)
    dot = max(-1.0, min(1.0, sum(x * y for x, y in zip(va, vb))))
    omega = math.acos(dot)
    if omega < 1e-9:
        return [a, b]
    out = []
    for i in range(n + 1):
        t = i / n
        s1, s2 = math.sin((1 - t) * omega) / math.sin(omega), math.sin(t * omega) / math.sin(omega)
        x, y, z = (s1 * p + s2 * q for p, q in zip(va, vb))
        out.append((math.degrees(math.atan2(z, math.hypot(x, y))), math.degrees(math.atan2(y, x))))
    return out


def bearing(a: tuple[float, float], b: tuple[float, float]) -> int:
    """Initial compass bearing from a to b, in whole degrees (0 = north, 90 = east)."""
    la1, la2, dl = math.radians(a[0]), math.radians(b[0]), math.radians(b[1] - a[1])
    y = math.sin(dl) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dl)
    return round(math.degrees(math.atan2(y, x)) % 360)


def along(a, b, fraction: float) -> tuple[float, float]:
    """The point a given fraction of the way from a to b along the great circle."""
    pts = great_circle(a, b, 200)
    return pts[max(0, min(len(pts) - 1, round(fraction * (len(pts) - 1))))]


class _Projection:
    """Equirectangular, scaled by cos(latitude) at the centre: plenty for a regional map."""

    def __init__(self, pts: list[tuple[float, float]]):
        lats, lons = [p[0] for p in pts], [p[1] for p in pts]
        lat0, lat1, lon0, lon1 = min(lats), max(lats), min(lons), max(lons)
        self.k = math.cos(math.radians((lat0 + lat1) / 2)) or 0.01
        span_y = max(lat1 - lat0, 2.5) * 1.35 + 1.2
        span_x = max((lon1 - lon0) * self.k, 2.5) * 1.35 + 1.2
        if span_x / span_y < W / H:  # widen or heighten to the box's shape
            span_x = span_y * W / H
        else:
            span_y = span_x * H / W
        self.cy, self.cx = (lat0 + lat1) / 2, (lon0 + lon1) / 2
        self.scale = W / span_x
        half_lon, half_lat = span_x / self.k / 2, span_y / 2
        self.bounds = (self.cx - half_lon, self.cy - half_lat, self.cx + half_lon, self.cy + half_lat)

    def __call__(self, lat: float, lon: float) -> tuple[float, float]:
        return (W / 2 + (lon - self.cx) * self.k * self.scale, H / 2 - (lat - self.cy) * self.scale)


def _clip(poly: list[tuple[float, float]], pad: float = 4) -> list[tuple[float, float]]:
    """Sutherland-Hodgman against the (slightly padded) map box."""
    def clip_edge(pts, inside, cross):
        out = []
        for i, cur in enumerate(pts):
            prev = pts[i - 1]
            if inside(cur):
                if not inside(prev):
                    out.append(cross(prev, cur))
                out.append(cur)
            elif inside(prev):
                out.append(cross(prev, cur))
        return out

    def at_x(x):
        return lambda p, q: (x, p[1] + (q[1] - p[1]) * (x - p[0]) / ((q[0] - p[0]) or 1e-9))

    def at_y(y):
        return lambda p, q: (p[0] + (q[0] - p[0]) * (y - p[1]) / ((q[1] - p[1]) or 1e-9), y)

    x0, y0, x1, y1 = -pad, -pad, W + pad, H + pad
    for inside, cross in ((lambda p: p[0] >= x0, at_x(x0)), (lambda p: p[0] <= x1, at_x(x1)),
                          (lambda p: p[1] >= y0, at_y(y0)), (lambda p: p[1] <= y1, at_y(y1))):
        poly = clip_edge(poly, inside, cross)
        if not poly:
            break
    return poly


def _path(points, close=False) -> str:
    if len(points) < 2:
        return ""
    d = "M" + "L".join(f"{x:.1f} {y:.1f}" for x, y in points)
    return d + ("Z" if close else "")


@lru_cache(maxsize=64)
def _land_path(bounds_key: tuple) -> str:
    lon0, lat0, lon1, lat1, k, scale, cx, cy = bounds_key

    def proj(lat, lon):
        return (W / 2 + (lon - cx) * k * scale, H / 2 - (lat - cy) * scale)

    parts = []
    for pts, (a, b, c, d) in _land():
        if c < lon0 - 1 or a > lon1 + 1 or d < lat0 - 1 or b > lat1 + 1:
            continue
        poly = _clip([proj(lat, lon) for lon, lat in pts])
        if len(poly) >= 3:
            parts.append(_path(poly, close=True))
    return "".join(parts)


def render(origin: tuple[float, float], dest: tuple[float, float], plane: tuple[float, float] | None = None) -> dict:
    route = great_circle(origin, dest)
    proj = _Projection(route + ([plane] if plane else []))
    lon0, lat0, lon1, lat1 = proj.bounds
    key = tuple(round(v, 3) for v in (lon0, lat0, lon1, lat1, proj.k, proj.scale, proj.cx, proj.cy))
    out = {"w": W, "h": H, "land": _land_path(key), "route": _path([proj(*p) for p in route]),
           "from": proj(*origin), "to": proj(*dest), "flown": "", "plane": None}
    if plane:
        out["plane"] = proj(*plane)
        out["flown"] = _path([proj(*p) for p in great_circle(origin, plane, 48)])
    return out
