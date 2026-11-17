"""Two pyosmium passes over an OSM extract: select, then build geometries.

Pass 1 (``select``) reads the whole extract once, with a C++ key filter
so Python only sees objects carrying a place key or a boundary. It writes
the places and administrative boundaries to a small file, and osmium's
BackReferenceWriter adds everything they reference: the nodes of a way,
the ways of a multipolygon or boundary relation. Its id bitmaps cost
about 2 GiB whatever the extract's size, since they are sized to OSM's
id range.

Pass 2 (``read``) reads only that small file, keeps node locations in
an index, and lets osmium assemble areas from closed ways and relations.
A tag filter hides the untagged member nodes from Python while the
location and area handlers still see them, so Python's cost follows the
number of places, not of nodes.
"""
from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass

import osmium
from osmium.filter import EmptyTagFilter, KeyFilter

from .catalogue import PLACE_KEYS, admin_level, kinds

logger = logging.getLogger(__name__)


@dataclass
class Place:
    """A point of interest. ``wkb`` is hex WKB: the node's point, or the
    area's multipolygon (the store reduces it to a point and an area)."""
    osm_type: str        # 'n' node, 'w' way, 'r' relation
    osm_id: int
    kinds: list[str]
    name: str | None
    tags: dict[str, str]
    wkb: str


@dataclass
class AdminArea:
    """An administrative boundary as a multipolygon (hex WKB)."""
    osm_type: str
    osm_id: int
    admin_level: int
    name: str | None
    tags: dict[str, str]
    wkb: str


def _wanted(obj) -> bool:
    """Pass-1 decision for an object that passed the key prefilter."""
    tags = obj.tags
    if obj.is_relation():
        if admin_level(tags) is not None:
            return True
        return tags.get("type") in ("multipolygon", "boundary") and bool(kinds(tags))
    if obj.is_way():
        # Open ways are lines (roads, railways), never places.
        return obj.is_closed() and (bool(kinds(tags)) or admin_level(tags) is not None)
    return bool(kinds(tags))


def select(src: str, out: str) -> Counter:
    """Pass 1: write the places and boundaries of ``src``, with everything
    they reference, to ``out``. Returns what was selected, by type."""
    selected: Counter = Counter()
    with osmium.BackReferenceWriter(out, ref_src=src, overwrite=True) as writer:
        for obj in osmium.FileProcessor(src).with_filter(
                KeyFilter(*PLACE_KEYS, "boundary")):
            if _wanted(obj):
                writer.add(obj)
                selected[obj.type_str()] += 1
    logger.info("selected %s from %s", dict(selected), src)
    return selected


def read(filtered: str, location_index: str = "flex_mem",
         skipped: Counter | None = None) -> Iterator[Place | AdminArea]:
    """Pass 2: the places and administrative areas in ``filtered``.

    ``location_index`` is an osmium node-location index; a large extract
    wants a file-backed one ("sparse_file_array,/path"), so the index
    lives on disk instead of in memory. Areas osmium cannot build a
    geometry for are counted in ``skipped`` and left out.
    """
    skipped = skipped if skipped is not None else Counter()
    wkb = osmium.geom.WKBFactory()
    processor = (osmium.FileProcessor(filtered)
                 .with_locations(location_index)
                 .with_areas()
                 .with_filter(EmptyTagFilter()))
    for obj in processor:
        if obj.is_node():
            place_kinds = kinds(obj.tags)
            if place_kinds and obj.location.valid():
                yield Place("n", obj.id, place_kinds, obj.tags.get("name"),
                            {t.k: t.v for t in obj.tags}, wkb.create_point(obj))
        elif obj.is_area():
            yield from _from_area(obj, wkb, skipped)


def _from_area(area, wkb, skipped: Counter) -> Iterator[Place | AdminArea]:
    tags = area.tags
    level = admin_level(tags)
    place_kinds = kinds(tags)
    if level is None and not place_kinds:
        return
    try:
        geom = wkb.create_multipolygon(area)
    except (RuntimeError, osmium.InvalidLocationError):
        skipped["area"] += 1
        return
    osm_type = "w" if area.from_way() else "r"
    osm_id = area.orig_id()
    name = tags.get("name")
    tag_dict = {t.k: t.v for t in tags}
    if level is not None:
        yield AdminArea(osm_type, osm_id, level, name, tag_dict, geom)
    if place_kinds:
        yield Place(osm_type, osm_id, place_kinds, name, tag_dict, geom)


def replication_timestamp(path: str) -> str | None:
    """When the extract's data was cut (its header), as ISO 8601, or None."""
    reader = osmium.io.Reader(path, osmium.osm.osm_entity_bits.NOTHING)
    try:
        return reader.header().get("osmosis_replication_timestamp") or None
    finally:
        reader.close()
