"""Load OpenStreetMap places and administrative areas into the stats store.

    python -m src.etl.load_osm_places [--url URL] [--extra-url URL ...]
                                      [--workdir DIR] [--force]

Downloads a Geofabrik extract (``OSM_PBF_URL``, Europe by default) and any
further ones (``OSM_EXTRA_URLS``, space-separated: the EU's outermost regions
are not part of Geofabrik's Europe), selects the places and boundaries
(src/osm_etl), loads them into the ``osm`` schema of the stats store next to
the NUTS polygons, tags each place with its NUTS-3 region, builds the country
outlines, and swaps the new tables in.

A run whose extracts all have the md5s of the last load does nothing unless
``--force``: Geofabrik rebuilds daily, so on a monthly schedule there is
always something new, and a rerun after a success is a no-op.

Disk: the extracts (35 GiB for Europe), the selected subsets and the node
location indexes all live in ``--workdir`` and are deleted at the end
unless ``--keep-files``.
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import os
import pathlib
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass

import httpx

from src.etl.data_description import DataDescription
from src.osm_etl import download, extract, store

logger = logging.getLogger(__name__)

DESCRIPTION = DataDescription(
    producer="load_osm_places",
    label="OpenStreetMap Places",
    theme="geography",
    summary=(
        "Everyday places mapped in OpenStreetMap, such as cafés, shops, "
        "schools, pharmacies, playgrounds, bus stops, factories and power "
        "plants, plus the boundaries of countries, regions and "
        "municipalities, so places can be counted in any of them."
    ),
    entities=("osm.place", "osm.admin_area", "osm.kind_count_nuts", "osm.country"),
    coverage=(
        "Held in the statistics warehouse, not the knowledge graph: read the "
        "documentation article store-places, then query it with SQL. In "
        "production, all of Europe as Geofabrik cuts it plus the Canary "
        "Islands, Guadeloupe, French Guiana, Martinique, Mayotte and "
        "La Réunion; Saint-Martin is missing. A place is a point or an area "
        "tagged as what it "
        "is (amenity, shop, tourism, leisure, office, craft, healthcare, "
        "education, historic, military, industrial, emergency) or one of "
        "the infrastructure values that are places (factories, water and "
        "power plants, substations, data centres, stations, bus stops, "
        "airports, settlements). Roads, railways, power lines, pylons and "
        "individual parking bays are not places. Each place carries its "
        "NUTS-3 region, from generalised NUTS outlines, so one within a few "
        "hundred metres of a regional border can be counted in the "
        "neighbour; places in countries outside NUTS have none and are "
        "counted by administrative area instead. OpenStreetMap is mapped by "
        "volunteers and its completeness varies by country and by kind of "
        "place: a count is what has been mapped, not a census of what "
        "exists, and a low count can mean little mapping."
    ),
    upstream="OpenStreetMap, via Geofabrik's daily extracts",
    update_freq="monthly",
    answers=(
        "How many cafés are there in Paris?",
        "Which NUTS-3 regions have the most playgrounds?",
        "Where are the factories and power plants in a region?",
        "How many pharmacies does each region of Portugal have?",
        "How many bus stops are there in Luxembourg City?",
        "How many schools are mapped in the European Union, by country?",
    ),
    use=(
        "Monthly, the platform downloads Geofabrik's extract of Europe, keeps "
        "the places and administrative boundaries, tags each place with its "
        "NUTS region, and counts places of each kind per region."
    ),
    references=(
        {
            "name": "OpenStreetMap",
            "publisher": "OpenStreetMap contributors",
            "url": "https://www.openstreetmap.org/copyright",
            "licence": "Open Database License (ODbL) 1.0",
            "licence_url": "https://opendatacommons.org/licenses/odbl/1-0/",
            "citation": "© OpenStreetMap contributors",
        },
        {
            "name": "Geofabrik download server",
            "publisher": "Geofabrik GmbH",
            "url": "https://download.geofabrik.de/",
        },
    ),
)

DEFAULT_URL = "https://download.geofabrik.de/europe-latest.osm.pbf"

#: Above this, pass 2 keeps node locations in a file instead of memory.
FILE_INDEX_BYTES = 1 << 30

#: Read by src.etl._run_wrapper into events.etl_run.summary.
LAST_SUMMARY: str | None = None


@dataclass(frozen=True)
class _Extract:
    url: str
    resolved: str
    md5: str


def _location_index(selected: pathlib.Path, index: pathlib.Path) -> str:
    if selected.stat().st_size > FILE_INDEX_BYTES:
        return f"sparse_file_array,{index}"
    return "flex_mem"


def _fingerprint(extracts: list[_Extract]) -> str:
    """What the load is of: one extract's md5, or a digest of all of them,
    so adding an extract counts as a change."""
    if len(extracts) == 1:
        return extracts[0].md5
    joined = "\n".join(sorted(f"{e.url} {e.md5}" for e in extracts))
    return hashlib.md5(joined.encode(), usedforsecurity=False).hexdigest()


# One argument per thing the two passes report back to the caller.
def _rows(sources: list[pathlib.Path], workdir: pathlib.Path,  # pylint: disable=too-many-arguments
          selected: Counter, skipped: Counter, *, keep_files: bool) -> Iterator:
    """Every extract's rows, the main one (last) included once.

    Extracts overlap at their edges. The extra ones are small enough to
    remember what they yielded, and go first, so the main extract is only
    checked against them rather than remembered itself.
    """
    seen: set[tuple] = set()
    last = len(sources) - 1
    for i, source in enumerate(sources):
        subset = workdir / f"selected-{i}.osm.pbf"
        index = workdir / f"node-locations-{i}.idx"
        try:
            selected.update(extract.select(str(source), str(subset)))
            for row in extract.read(str(subset), _location_index(subset, index), skipped):
                key = (type(row).__name__, row.osm_type, row.osm_id)
                if key in seen:
                    continue
                if i != last:
                    seen.add(key)
                yield row
        finally:
            if not keep_files:
                subset.unlink(missing_ok=True)
                index.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    global LAST_SUMMARY  # pylint: disable=global-statement
    parser = argparse.ArgumentParser(prog="load_osm_places", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=os.environ.get("OSM_PBF_URL", DEFAULT_URL))
    parser.add_argument("--extra-url", action="append",
                        default=os.environ.get("OSM_EXTRA_URLS", "").split(),
                        help="a further extract; repeatable")
    parser.add_argument("--workdir", type=pathlib.Path,
                        default=pathlib.Path(os.environ.get("OSM_WORKDIR", "/var/tmp/osm")))
    parser.add_argument("--force", action="store_true",
                        help="load even when the extract matches the last load")
    parser.add_argument("--keep-files", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    dsn = os.environ["STATS_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

    urls = [*args.extra_url, args.url]          # the main extract last: see _rows
    with httpx.Client() as client:
        extracts = []
        for url in urls:
            resolved = download.resolve(url, client)
            extracts.append(_Extract(url, resolved, download.remote_md5(resolved, client)))
        fingerprint = _fingerprint(extracts)
        if not args.force and fingerprint == store.last_md5(dsn):
            LAST_SUMMARY = f"unchanged: {' '.join(urls)} are already loaded"
            print(f"summary: {LAST_SUMMARY}")
            return 0
        sources = [download.fetch(e.resolved, args.workdir, e.md5, client) for e in extracts]

    selected: Counter = Counter()
    skipped: Counter = Counter()
    result = store.load(
        dsn, _rows(sources, args.workdir, selected, skipped, keep_files=args.keep_files),
        source_url=args.url, md5=fingerprint,
        data_timestamp=extract.replication_timestamp(str(sources[-1])),
        extra_urls=args.extra_url)
    # Only now: a failed load keeps the extracts, so a retry on the same
    # volume skips the downloads.
    if not args.keep_files:
        for source in sources:
            source.unlink(missing_ok=True)

    LAST_SUMMARY = (
        f"{result.places} places, {result.admin_areas} admin areas, "
        f"{result.countries} countries, {len(args.extra_url)} extra extracts, "
        f"{result.places_without_nuts} places outside NUTS, "
        f"{skipped['area']} areas without geometry, "
        f"selected {dict(selected)}, {result.seconds:.0f}s in the store")
    print(f"summary: {LAST_SUMMARY}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
