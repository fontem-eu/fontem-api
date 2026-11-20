"""Build src/data/nuts/nuts3_crosswalk.json: older NUTS 3 codes -> NUTS 2024.

The data Dargle holds is coded in whichever NUTS version its source used:
cohesion projects of 2014-2020 in NUTS 2013/2016, contracts until 2024 in
NUTS 2021, newer ones in 2024 (Lisbon is PT170 in 2021 and PT1A0 in 2024).
The reader's region estimate is a 2024 code (src/data/nuts_locate.py), so
ranking results near the reader needs to know which older codes are the same
place.

For every NUTS 3 code of 2013, 2016 and 2021 that is not a 2024 code, sample a
grid of points inside the old region and record every 2024 region holding at
least MIN_SHARE of them: a region that was split maps to each of its
successors (PT170, Lisbon until 2024, is now PT1A0 Grande Lisboa and PT1B0
Peninsula de Setubal), so a reader in either is near what is coded PT170.
Boundaries from Eurostat GISCO (1:10M, EPSG:4326).

Usage (needs network; writes the JSON next to the gazetteer):
    python scripts/build_nuts_crosswalk.py
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.data import nuts_locate  # noqa: E402  pylint: disable=wrong-import-position

GISCO = ("https://gisco-services.ec.europa.eu/distribution/v2/nuts/geojson/"
         "NUTS_RG_10M_{year}_4326_LEVL_3.geojson")
OLDER = (2021, 2016, 2013)  # newest first: a reused code means its latest place
OUT = os.path.join(os.path.dirname(__file__), "..", "src", "data", "nuts", "nuts3_crosswalk.json")
#: Grid points per side over an old region's bounding box.
GRID = 24
#: Share of the old region's sampled points a 2024 region must hold.
MIN_SHARE = 0.05


def _features(year: int) -> list[dict]:
    with urllib.request.urlopen(GISCO.format(year=year), timeout=120) as resp:  # noqa: S310
        return json.load(resp)["features"]


def _region(feature: dict) -> nuts_locate.Region | None:
    polys = nuts_locate._rings(feature["geometry"])  # pylint: disable=protected-access
    if not polys:
        return None
    xs = [x for p in polys for r in p for x, _ in r]
    ys = [y for p in polys for r in p for _, y in r]
    return nuts_locate.Region(
        code=feature["properties"]["NUTS_ID"], name="", country="",
        polygons=tuple(tuple(tuple(r) for r in p) for p in polys),
        bbox=(min(xs), min(ys), max(xs), max(ys)))


def _locate(code: str, lat: float, lon: float) -> str | None:
    region = nuts_locate.region_at(lat, lon)
    return region.code if region is not None and region.code[:2] == code[:2] else None


def successors(feature: dict) -> list[str]:
    """The 2024 regions covering at least MIN_SHARE of an older region."""
    old = _region(feature)
    if old is None:
        return []
    hits: dict[str, int] = {}
    inside = 0
    for i in range(GRID):
        for j in range(GRID):
            lon = old.bbox[0] + (old.bbox[2] - old.bbox[0]) * (i + 0.5) / GRID
            lat = old.bbox[1] + (old.bbox[3] - old.bbox[1]) * (j + 0.5) / GRID
            if not nuts_locate._contains(old, lon, lat):  # pylint: disable=protected-access
                continue
            inside += 1
            code = _locate(old.code, lat, lon)
            if code:
                hits[code] = hits.get(code, 0) + 1
    if not inside:  # smaller than a grid cell: its first vertex stands for it
        lon, lat = old.polygons[0][0][0]
        code = _locate(old.code, lat, lon)
        return [code] if code else []
    return sorted(code for code, n in hits.items() if n / inside >= MIN_SHARE)


def build() -> dict[str, list[str]]:
    current = {r.code for r in nuts_locate.regions()}
    mapping: dict[str, list[str]] = {}
    for year in OLDER:
        for feature in _features(year):
            code = feature["properties"]["NUTS_ID"]
            if code in current or code in mapping:
                continue
            found = successors(feature)
            if found:
                mapping[code] = found
    return dict(sorted(mapping.items()))


def main() -> int:
    mapping = build()
    with open(OUT, "w", encoding="utf-8") as handle:
        json.dump({"source": ("Eurostat GISCO NUTS 2013/2016/2021 -> the 2024 regions "
                              f"covering at least {MIN_SHARE:.0%} of each older one"),
                   "map": mapping}, handle, ensure_ascii=False, indent=0)
        handle.write("\n")
    print(f"{len(mapping)} older NUTS 3 codes mapped to 2024 -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
