"""The ``osm`` schema of the stats store: load, tag with NUTS, swap in.

Tables (after a load):

``osm.place``            one row per place: kinds, name, all OSM tags, a
                         point (an area's point on surface), the area's
                         size, and the NUTS-3 region the point lies in
``osm.admin_area``       administrative boundaries as multipolygons, by
                         OSM admin_level (2 country ... 8 municipality ...)
``osm.kind_count_nuts``  places per kind per NUTS region, levels 0-3
``osm.country``          one outline per NUTS-0 country, with ``in_eu``
``osm.extract``          one row per load: source, data timestamp, counts

France, Spain, the Netherlands and Norway have boundary relations reaching
outside any European extract, so OSM's own country polygon cannot be
assembled. Their ``osm.country`` outline is the union of their OSM regions
(admin_level 4, by ISO 3166-2 prefix), which covers what is loaded: for
France and Spain that includes the EU's outermost regions when their extracts
are loaded too. A NUTS-3 region no OSM region covers (Ceuta) adds its NUTS
outline, and ``nuts_fill`` says so.

A load fills ``*_load`` tables and swaps them in with one transaction at
the end, so readers see the previous extract until the new one is whole.

NUTS tagging uses ``fontem_stats.nuts_region`` (GISCO 1:10M, generalised):
a place within a few hundred metres of a NUTS border can land in the
neighbour, and one on a coast just outside the generalised outline gets
the nearest region within ``NEAREST_NUTS_DEGREES``. Places outside NUTS
coverage keep ``nuts3`` NULL; count them by administrative area instead.

Example: cafés in Paris (the commune, OSM admin_level 8)::

    SELECT count(*)
    FROM osm.place p
    JOIN osm.admin_area a ON ST_Covers(a.geom, p.geom)
    WHERE a.admin_level = 8 AND a.name = 'Paris'
      AND p.kinds @> '{amenity=cafe}';
"""
from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

import psycopg
from psycopg.types.json import Jsonb

from .countries import Country, reference_countries
from .extract import AdminArea, Place

logger = logging.getLogger(__name__)

#: How far (degrees, about 2 km) a place outside every NUTS-3 outline may
#: be from the nearest one and still be tagged with it: the generalised
#: 1:10M coastline cuts off harbours, beaches and piers.
NEAREST_NUTS_DEGREES = 0.02

BATCH = 20_000

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS osm;

CREATE TABLE IF NOT EXISTS osm.extract (
    id                   bigserial        PRIMARY KEY,
    source_url           text             NOT NULL,
    md5                  text,
    data_timestamp       timestamptz,
    loaded_at            timestamptz      NOT NULL DEFAULT now(),
    places               bigint           NOT NULL,
    admin_areas          bigint           NOT NULL,
    places_without_nuts  bigint           NOT NULL,
    seconds              double precision NOT NULL
);
ALTER TABLE osm.extract
    ADD COLUMN IF NOT EXISTS extra_urls text[] NOT NULL DEFAULT '{}';

-- A point inside an area. ST_PointOnSurface can throw on a broken
-- polygon; the centroid is good enough for that rare case.
CREATE OR REPLACE FUNCTION osm.point_on_surface(g geometry)
RETURNS geometry LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $$
BEGIN
    RETURN ST_PointOnSurface(g);
EXCEPTION WHEN OTHERS THEN
    RETURN ST_Centroid(g);
END $$;
"""

LOAD_TABLES_SQL = """
DROP TABLE IF EXISTS osm.place_load, osm.admin_area_load, osm.kind_count_nuts_load,
    osm.country_load;

CREATE TABLE osm.place_load (
    osm_type  char(1)               NOT NULL,
    osm_id    bigint                NOT NULL,
    kinds     text[]                NOT NULL,
    name      text,
    tags      jsonb                 NOT NULL,
    geom      geometry(Point, 4326) NOT NULL,
    area_m2   double precision,
    nuts3     text
);

CREATE TABLE osm.admin_area_load (
    osm_type     char(1)                      NOT NULL,
    osm_id       bigint                       NOT NULL,
    admin_level  smallint                     NOT NULL,
    name         text,
    tags         jsonb                        NOT NULL,
    geom         geometry(MultiPolygon, 4326) NOT NULL,
    area_km2     double precision             NOT NULL
);
"""

STAGE_SQL = """
-- NUTS-3 outlines cut into pieces of at most 128 vertices: a point is
-- tested against one small piece its bounding box hits instead of a
-- region's whole outline, which is what makes tagging tens of millions
-- of places affordable.
DROP TABLE IF EXISTS pg_temp.nuts3_part;
CREATE TEMP TABLE nuts3_part AS
    SELECT code, ST_Subdivide(geometry, 128) AS geom
    FROM fontem_stats.nuts_region
    WHERE level = 3 AND valid_until IS NULL;
CREATE INDEX ON nuts3_part USING gist (geom);
ANALYZE nuts3_part;
CREATE TEMP TABLE IF NOT EXISTS country_ref (
    code text PRIMARY KEY, iso2 text NOT NULL, name text, in_eu boolean NOT NULL);
CREATE TEMP TABLE IF NOT EXISTS place_stage (
    osm_type char(1), osm_id bigint, kinds text[], name text, tags jsonb, wkb text);
CREATE TEMP TABLE IF NOT EXISTS admin_stage (
    osm_type char(1), osm_id bigint, admin_level smallint, name text,
    tags jsonb, wkb text);
"""

# Points stay points; an area becomes its point on surface plus its size.
# The NUTS-3 region is looked up here, so each row is written once.
FLUSH_PLACES_SQL = """
INSERT INTO osm.place_load (osm_type, osm_id, kinds, name, tags, geom, area_m2, nuts3)
SELECT s.osm_type, s.osm_id, s.kinds, s.name, s.tags, p.pt,
       CASE WHEN p.is_area THEN ST_Area(p.g::geography) END,
       (SELECT n.code FROM nuts3_part n WHERE ST_Intersects(n.geom, p.pt) LIMIT 1)
FROM place_stage s
CROSS JOIN LATERAL (
    SELECT g.g, GeometryType(g.g) <> 'POINT' AS is_area,
           CASE WHEN GeometryType(g.g) = 'POINT' THEN g.g
                ELSE osm.point_on_surface(g.g) END AS pt
    FROM (SELECT ST_SetSRID(s.wkb::geometry, 4326) AS g) g
) p;
TRUNCATE place_stage;
"""

FLUSH_ADMIN_SQL = """
INSERT INTO osm.admin_area_load (osm_type, osm_id, admin_level, name, tags, geom, area_km2)
SELECT osm_type, osm_id, admin_level, name, tags, g, ST_Area(g::geography) / 1e6
FROM (
    SELECT s.*, ST_Multi(CASE WHEN ST_IsValid(x.g) THEN x.g
                              ELSE ST_CollectionExtract(ST_MakeValid(x.g), 3) END) AS g
    FROM admin_stage s
    CROSS JOIN LATERAL (SELECT ST_SetSRID(s.wkb::geometry, 4326) AS g) x
) v
WHERE NOT ST_IsEmpty(g);
TRUNCATE admin_stage;
"""

INDEX_SQL = """
ALTER TABLE osm.place_load ADD CONSTRAINT place_load_pkey PRIMARY KEY (osm_type, osm_id);
CREATE INDEX place_load_geom_idx  ON osm.place_load USING gist (geom);
CREATE INDEX place_load_kinds_idx ON osm.place_load USING gin (kinds);
CREATE INDEX place_load_nuts3_idx ON osm.place_load (nuts3);
ALTER TABLE osm.admin_area_load
    ADD CONSTRAINT admin_area_load_pkey PRIMARY KEY (osm_type, osm_id);
CREATE INDEX admin_area_load_geom_idx  ON osm.admin_area_load USING gist (geom);
CREATE INDEX admin_area_load_level_idx ON osm.admin_area_load (admin_level, name);
CREATE INDEX admin_area_load_name_idx  ON osm.admin_area_load (name);
"""

NEAREST_NUTS_SQL = """
UPDATE osm.place_load p SET nuts3 = m.code
FROM (
    SELECT q.osm_type, q.osm_id, n.code
    FROM osm.place_load q
    CROSS JOIN LATERAL (
        SELECT code FROM nuts3_part n
        WHERE ST_DWithin(n.geom, q.geom, %(degrees)s)
        ORDER BY n.geom <-> q.geom
        LIMIT 1
    ) n
    WHERE q.nuts3 IS NULL
) m
WHERE p.osm_type = m.osm_type AND p.osm_id = m.osm_id;
"""

# NUTS codes nest by prefix: FR101 is in FR10, FR1 and FR.
KIND_COUNTS_SQL = """
CREATE TABLE osm.kind_count_nuts_load AS
SELECT left(nuts3, lvl + 2) AS nuts_code, lvl::smallint AS nuts_level,
       kind, count(*)::bigint AS places
FROM osm.place_load, unnest(kinds) AS kind, generate_series(0, 3) AS lvl
WHERE nuts3 IS NOT NULL
GROUP BY 1, 2, 3;
ALTER TABLE osm.kind_count_nuts_load
    ADD CONSTRAINT kind_count_nuts_load_pkey PRIMARY KEY (nuts_code, kind);
CREATE INDEX kind_count_nuts_load_kind_idx ON osm.kind_count_nuts_load (kind, nuts_level);
"""

# A country's own boundary when OSM's relation could be assembled, else the
# union of its regions, plus the outline of any NUTS-3 region they miss.
COUNTRY_SQL = """
CREATE TABLE osm.country_load (
    code         text                         NOT NULL,
    iso2         text                         NOT NULL,
    name         text                         NOT NULL,
    in_eu        boolean                      NOT NULL,
    built_from   text                         NOT NULL,
    osm_regions  text[]                       NOT NULL,
    nuts_fill    text[]                       NOT NULL,
    area_km2     double precision             NOT NULL,
    geom         geometry(MultiPolygon, 4326) NOT NULL
);

INSERT INTO osm.country_load
SELECT DISTINCT ON (r.code)
       r.code, r.iso2, COALESCE(r.name, a.name, r.code), r.in_eu, 'osm_boundary',
       '{}'::text[], '{}'::text[], a.area_km2, a.geom
FROM country_ref r
JOIN osm.admin_area_load a
  ON a.admin_level = 2 AND a.osm_type = 'r'
 AND upper(COALESCE(a.tags->>'ISO3166-1:alpha2', a.tags->>'ISO3166-1')) = r.iso2
ORDER BY r.code, a.area_km2 DESC;

WITH regions AS (
    SELECT r.code, r.iso2, r.name, r.in_eu,
           array_agg(DISTINCT a.tags->>'ISO3166-2') AS codes,
           ST_Union(a.geom) AS g
    FROM country_ref r
    JOIN osm.admin_area_load a
      ON a.admin_level = 4 AND a.tags->>'ISO3166-2' LIKE r.iso2 || '-%'
    WHERE NOT EXISTS (SELECT 1 FROM osm.country_load c WHERE c.code = r.code)
    GROUP BY r.code, r.iso2, r.name, r.in_eu
), fill AS (
    SELECT reg.code, array_agg(n.code::text ORDER BY n.code) AS codes,
           ST_Union(n.geometry) AS g
    FROM regions reg
    JOIN fontem_stats.nuts_region n
      ON n.level = 3 AND n.valid_until IS NULL AND n.country_code = reg.code
     AND NOT ST_Covers(reg.g, ST_PointOnSurface(n.geometry))
    GROUP BY reg.code
), merged AS (
    SELECT reg.code, reg.iso2, reg.name, reg.in_eu, reg.codes,
           COALESCE(fill.codes, '{}'::text[]) AS fill_codes,
           ST_Multi(ST_CollectionExtract(
               CASE WHEN fill.g IS NULL THEN reg.g ELSE ST_Union(reg.g, fill.g) END, 3)) AS g
    FROM regions reg LEFT JOIN fill ON fill.code = reg.code
)
INSERT INTO osm.country_load
SELECT m.code, m.iso2,
       COALESCE(m.name, (SELECT n.name FROM fontem_stats.nuts_region n
                         WHERE n.level = 0 AND n.code = m.code), m.code),
       m.in_eu, 'osm_regions', m.codes, m.fill_codes,
       ST_Area(m.g::geography) / 1e6, m.g
FROM merged m;

ALTER TABLE osm.country_load ADD CONSTRAINT country_load_pkey PRIMARY KEY (code);
CREATE INDEX country_load_geom_idx ON osm.country_load USING gist (geom);
"""

# Table and index renames in one transaction: readers block for the
# moment it takes, then see the new extract whole.
SWAP_SQL = """
DROP TABLE IF EXISTS osm.place, osm.admin_area, osm.kind_count_nuts, osm.country;
ALTER TABLE osm.place_load RENAME TO place;
ALTER INDEX osm.place_load_pkey RENAME TO place_pkey;
ALTER INDEX osm.place_load_geom_idx RENAME TO place_geom_idx;
ALTER INDEX osm.place_load_kinds_idx RENAME TO place_kinds_idx;
ALTER INDEX osm.place_load_nuts3_idx RENAME TO place_nuts3_idx;
ALTER TABLE osm.admin_area_load RENAME TO admin_area;
ALTER INDEX osm.admin_area_load_pkey RENAME TO admin_area_pkey;
ALTER INDEX osm.admin_area_load_geom_idx RENAME TO admin_area_geom_idx;
ALTER INDEX osm.admin_area_load_level_idx RENAME TO admin_area_level_idx;
ALTER INDEX osm.admin_area_load_name_idx RENAME TO admin_area_name_idx;
ALTER TABLE osm.kind_count_nuts_load RENAME TO kind_count_nuts;
ALTER INDEX osm.kind_count_nuts_load_pkey RENAME TO kind_count_nuts_pkey;
ALTER INDEX osm.kind_count_nuts_load_kind_idx RENAME TO kind_count_nuts_kind_idx;
ALTER TABLE osm.country_load RENAME TO country;
ALTER INDEX osm.country_load_pkey RENAME TO country_pkey;
ALTER INDEX osm.country_load_geom_idx RENAME TO country_geom_idx;
COMMENT ON TABLE osm.place IS
    'OpenStreetMap places. (c) OpenStreetMap contributors, ODbL 1.0.';
COMMENT ON TABLE osm.admin_area IS
    'OpenStreetMap administrative boundaries. (c) OpenStreetMap contributors, ODbL 1.0.';
COMMENT ON TABLE osm.country IS
    'Country outlines from OpenStreetMap, (c) OpenStreetMap contributors, ODbL 1.0; '
    'nuts_fill regions from GISCO NUTS.';
-- The tables are new on every load, so the Data Studio's and the assistant's
-- read-only role gets them here, in the transaction that publishes them.
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fontem_reader') THEN
        GRANT USAGE ON SCHEMA osm TO fontem_reader;
        GRANT SELECT ON ALL TABLES IN SCHEMA osm TO fontem_reader;
    END IF;
END $$;
"""


@dataclass
class LoadResult:
    places: int
    admin_areas: int
    places_without_nuts: int
    seconds: float
    countries: int = 0


def _session(conn: psycopg.Connection) -> None:
    # A load runs for hours on a large extract; the role's defaults are
    # sized for API queries.
    conn.execute("SET statement_timeout = 0")
    conn.execute("SET maintenance_work_mem = '256MB'")


# One keyword per thing the load records about itself.
def load(dsn: str, rows: Iterable[Place | AdminArea], *,  # pylint: disable=too-many-locals,too-many-arguments
         source_url: str, md5: str | None, data_timestamp: str | None,
         extra_urls: Iterable[str] = (),
         countries: Iterable[Country] | None = None) -> LoadResult:
    """Load ``rows`` into fresh tables, tag them, and swap them in."""
    started = time.monotonic()
    counts: Counter = Counter()
    with psycopg.connect(dsn, autocommit=True) as conn:
        _session(conn)
        conn.execute(SCHEMA_SQL)
        conn.execute(LOAD_TABLES_SQL)
        conn.execute(STAGE_SQL)
        places: list[Place] = []
        areas: list[AdminArea] = []
        for row in rows:
            if isinstance(row, Place):
                places.append(row)
                if len(places) >= BATCH:
                    counts["places"] += _flush_places(conn, places)
            else:
                areas.append(row)
                if len(areas) >= BATCH // 10:
                    counts["admin_areas"] += _flush_admin(conn, areas)
        counts["places"] += _flush_places(conn, places)
        counts["admin_areas"] += _flush_admin(conn, areas)
        logger.info("loaded %d places, %d admin areas; indexing",
                    counts["places"], counts["admin_areas"])
        conn.execute(INDEX_SQL)
        conn.execute(NEAREST_NUTS_SQL, {"degrees": NEAREST_NUTS_DEGREES})
        without = conn.execute(
            "SELECT count(*) FROM osm.place_load WHERE nuts3 IS NULL").fetchone()[0]
        conn.execute(KIND_COUNTS_SQL)
        country_count = _build_countries(
            conn, reference_countries() if countries is None else countries)
        seconds = time.monotonic() - started
        with conn.transaction():
            conn.execute(SWAP_SQL)
            conn.execute(
                """INSERT INTO osm.extract (source_url, md5, data_timestamp, places,
                       admin_areas, places_without_nuts, seconds, extra_urls)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (source_url, md5, data_timestamp, counts["places"],
                 counts["admin_areas"], without, seconds, list(extra_urls)))
        conn.execute("ANALYZE osm.place; ANALYZE osm.admin_area; "
                     "ANALYZE osm.kind_count_nuts; ANALYZE osm.country")
    return LoadResult(counts["places"], counts["admin_areas"], without, seconds,
                      country_count)


def _build_countries(conn: psycopg.Connection, countries: Iterable[Country]) -> int:
    with conn.cursor() as cur:
        cur.execute("TRUNCATE country_ref")
        cur.executemany(
            "INSERT INTO country_ref (code, iso2, name, in_eu) VALUES (%s, %s, %s, %s)",
            [(c.code, c.iso2, c.name, c.in_eu) for c in countries])
    conn.execute(COUNTRY_SQL)
    return conn.execute("SELECT count(*) FROM osm.country_load").fetchone()[0]


def _flush_places(conn: psycopg.Connection, batch: list[Place]) -> int:
    if not batch:
        return 0
    with conn.transaction(), conn.cursor() as cur:
        with cur.copy("COPY place_stage (osm_type, osm_id, kinds, name, tags, wkb) "
                      "FROM STDIN") as copy:
            for p in batch:
                copy.write_row((p.osm_type, p.osm_id, p.kinds, p.name,
                                Jsonb(p.tags), p.wkb))
        cur.execute(FLUSH_PLACES_SQL)
    n = len(batch)
    batch.clear()
    return n


def _flush_admin(conn: psycopg.Connection, batch: list[AdminArea]) -> int:
    if not batch:
        return 0
    with conn.transaction(), conn.cursor() as cur:
        with cur.copy("COPY admin_stage (osm_type, osm_id, admin_level, name, tags, wkb) "
                      "FROM STDIN") as copy:
            for a in batch:
                copy.write_row((a.osm_type, a.osm_id, a.admin_level, a.name,
                                Jsonb(a.tags), a.wkb))
        cur.execute(FLUSH_ADMIN_SQL)
    n = len(batch)
    batch.clear()
    return n


def last_md5(dsn: str) -> str | None:
    """The md5 of the extract the current tables came from, if any."""
    with psycopg.connect(dsn) as conn:
        exists = conn.execute("SELECT to_regclass('osm.extract')").fetchone()[0]
        if exists is None:
            return None
        row = conn.execute(
            "SELECT md5 FROM osm.extract ORDER BY id DESC LIMIT 1").fetchone()
        return row[0] if row else None
