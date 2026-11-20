"""Which NUTS 3 region a point is in, from the boundaries bundled with the API.

The reader's region estimate (GET /geo/client-region) places their IP address
with DB-IP's city database and then here. The boundaries are Eurostat's 1:10M
generalisation (src/api/data/nuts3.geojson), coarse enough that a coastal
city's point can land in the sea just off its own region, so a point inside
no region takes the nearest one within NEAREST_KM, measured to the region's
vertices, and anything further is outside every region (Montreal, a ship).

Pure Python: 1,345 regions, a bounding-box test first, then even-odd ray
casting over the few that pass it. A lookup is well under a millisecond.
"""
from __future__ import annotations

import functools
import json
import math
import os
from dataclasses import dataclass

_GEOJSON = os.path.join(os.path.dirname(__file__), "..", "api", "data", "nuts3.geojson")

#: How far off a region's coast or border a point may fall and still be in it.
NEAREST_KM = 25.0
_KM_PER_DEGREE = 111.32


@dataclass(frozen=True)
class Region:
    code: str
    name: str
    country: str
    #: Each polygon is a list of rings (outer first, then holes) of (lon, lat).
    polygons: tuple[tuple[tuple[tuple[float, float], ...], ...], ...]
    bbox: tuple[float, float, float, float]  # min lon, min lat, max lon, max lat


def _rings(geometry: dict) -> list[list[list[tuple[float, float]]]]:
    if geometry["type"] == "Polygon":
        polys = [geometry["coordinates"]]
    elif geometry["type"] == "MultiPolygon":
        polys = geometry["coordinates"]
    else:
        return []
    return [[[(float(x), float(y)) for x, y, *_ in ring] for ring in poly] for poly in polys]


@functools.lru_cache(maxsize=1)
def regions() -> tuple[Region, ...]:
    with open(_GEOJSON, encoding="utf-8") as handle:
        features = json.load(handle)["features"]
    out = []
    for feature in features:
        props, polys = feature["properties"], _rings(feature["geometry"])
        if not polys:
            continue
        xs = [x for poly in polys for ring in poly for x, _ in ring]
        ys = [y for poly in polys for ring in poly for _, y in ring]
        out.append(Region(
            code=props["nuts_code"], name=props.get("name") or props["nuts_code"],
            country=props.get("country") or props["nuts_code"][:2],
            polygons=tuple(tuple(tuple(ring) for ring in poly) for poly in polys),
            bbox=(min(xs), min(ys), max(xs), max(ys)),
        ))
    return tuple(out)


def _inside_ring(lon: float, lat: float, ring: tuple[tuple[float, float], ...]) -> bool:
    inside = False
    j = len(ring) - 1
    for i, (xi, yi) in enumerate(ring):
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _contains(region: Region, lon: float, lat: float) -> bool:
    # Even-odd over a polygon's rings: inside the outer ring and in no hole.
    return any(sum(_inside_ring(lon, lat, ring) for ring in poly) % 2 == 1
               for poly in region.polygons)


def _km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Equirectangular distance: exact enough over tens of kilometres."""
    x = (lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot(x, lat2 - lat1) * _KM_PER_DEGREE


def region_at(lat: float, lon: float) -> Region | None:
    """The NUTS 3 region at (lat, lon), or the nearest one within NEAREST_KM."""
    margin = NEAREST_KM / _KM_PER_DEGREE / max(math.cos(math.radians(lat)), 0.2)
    near = [r for r in regions()
            if r.bbox[0] - margin <= lon <= r.bbox[2] + margin
            and r.bbox[1] - margin <= lat <= r.bbox[3] + margin]
    for region in near:
        if (region.bbox[0] <= lon <= region.bbox[2] and region.bbox[1] <= lat <= region.bbox[3]
                and _contains(region, lon, lat)):
            return region
    best, best_km = None, NEAREST_KM
    for region in near:
        for poly in region.polygons:
            for x, y in poly[0]:
                distance = _km(lon, lat, x, y)
                if distance < best_km:
                    best, best_km = region, distance
    return best


_CROSSWALK = os.path.join(os.path.dirname(__file__), "nuts", "nuts3_crosswalk.json")


@functools.lru_cache(maxsize=1)
def _older_codes() -> dict[str, tuple[str, ...]]:
    """2024 NUTS 3 code -> the older codes (2013/2016/2021) that cover it."""
    with open(_CROSSWALK, encoding="utf-8") as handle:
        mapping: dict[str, list[str]] = json.load(handle)["map"]
    out: dict[str, list[str]] = {}
    for old, new_codes in mapping.items():
        for new in new_codes:
            out.setdefault(new, []).append(old)
    return {new: tuple(sorted(olds)) for new, olds in out.items()}


@dataclass(frozen=True)
class Nearby:
    """What counts as near a region, in every NUTS version the data uses:
    the same NUTS 3 region, the same NUTS 2, the same NUTS 1, the same country."""
    level3: tuple[str, ...]
    level2: tuple[str, ...]
    level1: tuple[str, ...]
    country: str


def nearby(code: str) -> Nearby:
    """The codes near ``code`` — a 2024 NUTS code of any level (PT1A0, PT1A,
    PT1 or PT) — at each level, including older codes for the same places."""
    code = code.upper()
    level = max(0, min(len(code) - 2, 3))
    current = [r.code for r in regions() if r.code.startswith(code)]
    olds = {old for c in current for old in _older_codes().get(c, ())}
    every = set(current) | olds | {code}
    return Nearby(
        level3=tuple(sorted(c for c in every if len(c) == 5)) if level == 3 else (),
        level2=tuple(sorted({c[:4] for c in every if len(c) >= 4})) if level >= 2 else (),
        level1=tuple(sorted({c[:3] for c in every if len(c) >= 3})) if level >= 1 else (),
        country=code[:2],
    )
