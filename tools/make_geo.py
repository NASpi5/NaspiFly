"""Build static/geo/world.json, the land and country borders behind the interactive maps.

The phone draws the maps itself from this one file, which the app keeps offline, so a map still works
in the air with no signal. Source: Natural Earth 1:50m (public domain), as TopoJSON in the world-atlas
package (https://github.com/topojson/world-atlas, ISC). Usage:

    curl -LO https://cdn.jsdelivr.net/npm/world-atlas@2/countries-50m.json
    python3 tools/make_geo.py countries-50m.json static/geo/world.json

Output: {"q": 100, "land": [ring, ...], "borders": [line, ...]} where each ring or line is a flat list of
whole numbers: the first point as lon*q, lat*q, then each next point as the difference from the one before.
Borders are the arcs two different countries share (coastlines are drawn by the land fill).
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from make_land import decode_arcs, ring_points, simplify, simplify_ring  # noqa: E402

Q = 100  # 0.01 degree, ~1 km: finer than the 1:50m source holds after simplifying


def encode(pts):
    out, px, py = [], 0, 0
    for i, (x, y) in enumerate(pts):
        qx, qy = round(x * Q), round(y * Q)
        if i and qx == px and qy == py:
            continue
        out += [qx, qy] if not i else [qx - px, qy - py]
        px, py = qx, qy
    return out


def main(src, dst, tol=0.02):
    topo = json.load(open(src))
    arcs = decode_arcs(topo)
    land = []
    for geom in topo["objects"]["land"]["geometries"]:
        polys = geom["arcs"] if geom["type"] == "MultiPolygon" else [geom["arcs"]]
        for poly in polys:
            for ring in poly:
                pts = simplify_ring(ring_points(ring, arcs), tol)
                if len(pts) >= 4:
                    land.append(encode(pts))
    users: dict[int, set] = {}
    for n, geom in enumerate(topo["objects"]["countries"]["geometries"]):
        polys = geom.get("arcs") or []
        polys = polys if geom["type"] == "MultiPolygon" else [polys]
        for poly in polys:
            for ring in poly:
                for i in ring:
                    users.setdefault(i if i >= 0 else ~i, set()).add(n)
    borders = []
    for i, who in sorted(users.items()):
        if len(who) > 1:
            pts = simplify(arcs[i], tol)
            if len(pts) >= 2:
                borders.append(encode(pts))
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    json.dump({"source": "Natural Earth 1:50m, public domain, via world-atlas (ISC)", "q": Q,
               "land": land, "borders": borders}, open(dst, "w"), separators=(",", ":"))
    print(f"{len(land)} land rings, {len(borders)} border lines, {os.path.getsize(dst) // 1024} KB")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
