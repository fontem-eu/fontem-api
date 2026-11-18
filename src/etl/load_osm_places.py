"""Load OpenStreetMap places and administrative areas into the stats store.

    python -m src.etl.load_osm_places [--url URL] [--workdir DIR] [--force]

Downloads a Geofabrik extract (``OSM_PBF_URL``, Europe by default),
selects the places and boundaries (src/osm_etl), loads them into the
``osm`` schema of the stats store next to the NUTS polygons, tags each
place with its NUTS-3 region, and swaps the new tables in.

A run whose extract has the md5 of the last load does nothing unless
``--force``: Geofabrik rebuilds daily, so on a monthly schedule there is
always something new, and a rerun after a success is a no-op.

Disk: the extract (35 GiB for Europe), the selected subset and the node
location index all live in ``--workdir`` and are deleted at the end
unless ``--keep-files``.
"""
from __future__ import annotations

import argparse
import logging
import os
import pathlib
import sys
from collections import Counter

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
    entities=("osm.place", "osm.admin_area", "osm.kind_count_nuts"),
    coverage=(
        "The extract the environment loads; in production all of Europe as "
        "Geofabrik cuts it. A place is a point or an area tagged as what it "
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


def _location_index(selected: pathlib.Path, workdir: pathlib.Path) -> str:
    if selected.stat().st_size > FILE_INDEX_BYTES:
        return f"sparse_file_array,{workdir / 'node-locations.idx'}"
    return "flex_mem"


def main(argv: list[str] | None = None) -> int:
    global LAST_SUMMARY  # pylint: disable=global-statement
    parser = argparse.ArgumentParser(prog="load_osm_places", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=os.environ.get("OSM_PBF_URL", DEFAULT_URL))
    parser.add_argument("--workdir", type=pathlib.Path,
                        default=pathlib.Path(os.environ.get("OSM_WORKDIR", "/var/tmp/osm")))
    parser.add_argument("--force", action="store_true",
                        help="load even when the extract matches the last load")
    parser.add_argument("--keep-files", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    dsn = os.environ["STATS_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

    with httpx.Client() as client:
        resolved = download.resolve(args.url, client)
        md5 = download.remote_md5(resolved, client)
        if not args.force and md5 == store.last_md5(dsn):
            LAST_SUMMARY = f"unchanged: {args.url} md5 {md5} is already loaded"
            print(f"summary: {LAST_SUMMARY}")
            return 0
        source = download.fetch(resolved, args.workdir, md5, client)

    selected_path = args.workdir / "selected.osm.pbf"
    scratch = [selected_path, args.workdir / "node-locations.idx"]
    try:
        selected = extract.select(str(source), str(selected_path))
        skipped: Counter = Counter()
        result = store.load(
            dsn,
            extract.read(str(selected_path), _location_index(selected_path, args.workdir),
                         skipped),
            source_url=args.url, md5=md5,
            data_timestamp=extract.replication_timestamp(str(source)))
    finally:
        if not args.keep_files:
            for path in scratch:
                path.unlink(missing_ok=True)
    # Only now: a failed load keeps the extract, so a retry on the same
    # volume skips the download.
    if not args.keep_files:
        source.unlink(missing_ok=True)

    LAST_SUMMARY = (
        f"{result.places} places, {result.admin_areas} admin areas, "
        f"{result.places_without_nuts} places outside NUTS, "
        f"{skipped['area']} areas without geometry, "
        f"selected {dict(selected)}, {result.seconds:.0f}s in the store")
    print(f"summary: {LAST_SUMMARY}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
