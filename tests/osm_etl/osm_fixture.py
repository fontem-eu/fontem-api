"""A tiny OSM file: places, things that are not places, and a municipality.

Everything sits inside the municipality "Testville" (-1..1 degrees on
both axes) except the two cafés placed to test NUTS tagging at and far
beyond its edge. The same outline is region ZZ-A of a country with no
boundary of its own; country YY, further off, has one.
"""
from __future__ import annotations

import pathlib

NODES = {
    # id: (lon, lat, tags)
    1: (0.001, 0.001, {"amenity": "cafe", "name": "Café A"}),
    2: (0.002, 0.002, {"amenity": "bench"}),
    3: (0.003, 0.003, {"highway": "milestone"}),        # not a place
    4: (0.004, 0.004, {"shop": "no"}),                  # negated
    5: (0.005, 0.005, {"emergency": "yes"}),            # an access rule
    6: (0.006, 0.006, {"amenity": "cafe;bar"}),
    7: (0.007, 0.007, {"man_made": "manhole"}),         # infrastructure
    8: (0.008, 0.008, {"man_made": "works", "product": "batteries"}),
    9: (1.01, 0.0, {"amenity": "cafe"}),                # just outside, 0.01 deg
    50: (5.0, 5.0, {"amenity": "cafe"}),                # far outside
    # A supermarket's outline, and a road through it.
    20: (0.01, 0.01, {}), 21: (0.02, 0.01, {}), 22: (0.02, 0.02, {}), 23: (0.01, 0.02, {}),
    # The municipality's outline.
    30: (-1.0, -1.0, {}), 31: (1.0, -1.0, {}), 32: (1.0, 1.0, {}), 33: (-1.0, 1.0, {}),
    # Country YY's outline.
    40: (10.0, 10.0, {}), 41: (11.0, 10.0, {}), 42: (11.0, 11.0, {}), 43: (10.0, 11.0, {}),
}

WAYS = {
    10: ([20, 21, 22, 23, 20], {"shop": "supermarket", "name": "Market"}),
    11: ([20, 21], {"highway": "residential"}),         # open: a line
    12: ([30, 31, 32, 33, 30], {}),
    13: ([40, 41, 42, 43, 40], {}),
}

RELATIONS = {
    100: ([("w", 12, "outer")], {"type": "boundary", "boundary": "administrative",
                                 "admin_level": "8", "name": "Testville"}),
    101: ([("w", 12, "outer")], {"type": "boundary", "boundary": "administrative",
                                 "admin_level": "4", "name": "Region A",
                                 "ISO3166-2": "ZZ-A"}),
    102: ([("w", 13, "outer")], {"type": "boundary", "boundary": "administrative",
                                 "admin_level": "2", "name": "Wyland",
                                 "ISO3166-1:alpha2": "YY"}),
}


def _tags(tags: dict) -> str:
    return "".join(f'<tag k="{k}" v="{v}"/>' for k, v in tags.items())


def write(path: pathlib.Path) -> pathlib.Path:
    """Write the fixture as OSM XML (which pyosmium reads like a PBF)."""
    attrs = 'version="1" timestamp="2026-11-01T00:00:00Z"'
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', '<osm version="0.6">']
    for nid, (lon, lat, tags) in sorted(NODES.items()):
        parts.append(f'<node id="{nid}" {attrs} lat="{lat}" lon="{lon}">{_tags(tags)}</node>')
    for wid, (refs, tags) in sorted(WAYS.items()):
        nds = "".join(f'<nd ref="{r}"/>' for r in refs)
        parts.append(f'<way id="{wid}" {attrs}>{nds}{_tags(tags)}</way>')
    for rid, (members, tags) in sorted(RELATIONS.items()):
        mems = "".join(f'<member type="{"way" if t == "w" else "node"}" ref="{r}" role="{role}"/>'
                       for t, r, role in members)
        parts.append(f'<relation id="{rid}" {attrs}>{mems}{_tags(tags)}</relation>')
    parts.append("</osm>")
    path.write_text("\n".join(parts), encoding="utf-8")
    return path
