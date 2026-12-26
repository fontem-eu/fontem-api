"""Loading into PostGIS: NUTS tagging, area reduction, counts, swap.

Needs a scratch PostGIS database in OSM_PG_TEST_DSN (skipped otherwise):
the test drops and recreates the ``osm`` schema there, and adds a test
NUTS region "ZZ001" covering -1..1 degrees, next to any real ones.
"""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import html
import os
import re

import psycopg
import pytest

from src import docs
from src.api.routers.query import _SQL_FORBIDDEN, _validate
from src.osm_etl import extract, store
from src.osm_etl.countries import Country

from . import osm_fixture

DSN = os.environ.get("OSM_PG_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="OSM_PG_TEST_DSN not set")

SQUARE = "SRID=4326;MULTIPOLYGON(((-1 -1,1 -1,1 1,-1 1,-1 -1)))"
#: A NUTS-3 region no OSM region covers.
UNCOVERED = "SRID=4326;MULTIPOLYGON(((3 3,4 3,4 4,3 4,3 3)))"
COUNTRIES = [Country("ZZ", "ZZ", "Zedland", True), Country("YY", "YY", "Wyland", False)]


@pytest.fixture
def db():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS osm CASCADE")
        conn.execute("""
            CREATE SCHEMA IF NOT EXISTS fontem_stats;
            CREATE TABLE IF NOT EXISTS fontem_stats.nuts_region (
                code text PRIMARY KEY, level smallint NOT NULL, name text NOT NULL,
                parent_code text, country_code char(2) NOT NULL,
                geometry geometry(MultiPolygon, 4326) NOT NULL,
                nuts_version text NOT NULL, valid_from date NOT NULL, valid_until date)""")
        conn.execute("""DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fontem_reader') THEN
                CREATE ROLE fontem_reader NOLOGIN;
            END IF; END $$""")
        conn.execute("GRANT USAGE ON SCHEMA fontem_stats, public TO fontem_reader")
        conn.execute("GRANT SELECT ON ALL TABLES IN SCHEMA fontem_stats TO fontem_reader")
        for code, level, parent, outline in (
                ("ZZ", 0, None, SQUARE), ("ZZ0", 1, "ZZ", SQUARE), ("ZZ00", 2, "ZZ0", SQUARE),
                ("ZZ001", 3, "ZZ00", SQUARE), ("ZZ002", 3, "ZZ00", UNCOVERED)):
            conn.execute(
                """INSERT INTO fontem_stats.nuts_region (code, level, name, parent_code,
                       country_code, geometry, nuts_version, valid_from)
                   VALUES (%s, %s, %s, %s, 'ZZ', %s, 'test', '2024-01-01')
                   ON CONFLICT (code) DO NOTHING""",
                (code, level, f"Test {code}", parent, outline))
        yield conn
        conn.execute("DROP SCHEMA IF EXISTS osm CASCADE")
        conn.execute("DELETE FROM fontem_stats.nuts_region WHERE code IN "
                     "('ZZ001', 'ZZ002')")
        conn.execute("DELETE FROM fontem_stats.nuts_region WHERE code = 'ZZ00'")
        conn.execute("DELETE FROM fontem_stats.nuts_region WHERE code = 'ZZ0'")
        conn.execute("DELETE FROM fontem_stats.nuts_region WHERE code = 'ZZ'")


def _load(tmp_path):
    src = osm_fixture.write(tmp_path / "fixture.osm")
    selected = tmp_path / "selected.osm.pbf"
    extract.select(str(src), str(selected))
    return store.load(DSN, extract.read(str(selected), "flex_mem"),
                      source_url="file://fixture", md5="abc", data_timestamp=None,
                      extra_urls=["file://extra"], countries=COUNTRIES)


def test_load_tags_places_with_nuts_and_reduces_areas_to_points(db, tmp_path):
    result = _load(tmp_path)
    assert (result.places, result.admin_areas, result.countries) == (7, 3, 2)
    nuts = dict(db.execute("SELECT osm_id, nuts3 FROM osm.place WHERE osm_type = 'n'"))
    assert nuts[1] == "ZZ001"
    assert nuts[9] == "ZZ001"      # 0.01 deg outside: the nearest region
    assert nuts[50] is None        # 4 deg outside: none
    assert result.places_without_nuts == 1
    geom_type, area = db.execute(
        "SELECT GeometryType(geom), area_m2 FROM osm.place WHERE osm_type = 'w'").fetchone()
    # A point, and the outline's size: 0.01 x 0.01 deg at the equator.
    assert geom_type == "POINT"
    assert 1.2e6 < area < 1.3e6


def test_cafes_counted_in_the_municipality_and_per_nuts_region(db, tmp_path):
    _load(tmp_path)
    in_testville = db.execute("""
        SELECT count(*) FROM osm.place p JOIN osm.admin_area a ON ST_Covers(a.geom, p.geom)
        WHERE a.admin_level = 8 AND a.name = 'Testville'
          AND p.kinds @> '{amenity=cafe}'""").fetchone()[0]
    assert in_testville == 2       # nodes 1 and 6; 9 and 50 lie outside
    per_level = dict(db.execute(
        "SELECT nuts_level, places FROM osm.kind_count_nuts WHERE kind = 'amenity=cafe'"))
    assert per_level == {0: 3, 1: 3, 2: 3, 3: 3}    # 1, 6 and 9


def test_a_second_load_replaces_the_first(db, tmp_path):
    _load(tmp_path)
    _load(tmp_path)
    assert db.execute("SELECT count(*) FROM osm.place").fetchone()[0] == 7
    assert db.execute("SELECT count(*) FROM osm.extract").fetchone()[0] == 2
    assert store.last_md5(DSN) == "abc"


def test_a_country_without_its_own_boundary_is_joined_from_its_regions(db, tmp_path):
    """France's relation reaches overseas, so no European extract can close it."""
    _load(tmp_path)
    row = db.execute("""
        SELECT name, in_eu, built_from, osm_regions, nuts_fill,
               ST_Covers(geom, ST_SetSRID(ST_MakePoint(0, 0), 4326)),
               ST_Covers(geom, ST_SetSRID(ST_MakePoint(3.5, 3.5), 4326))
        FROM osm.country WHERE code = 'ZZ'""").fetchone()
    # ZZ-A covers ZZ001; ZZ002 has no OSM region and comes from NUTS.
    assert row == ("Zedland", True, "osm_regions", ["ZZ-A"], ["ZZ002"], True, True)


def test_a_country_with_its_own_boundary_uses_it(db, tmp_path):
    _load(tmp_path)
    row = db.execute("""SELECT name, in_eu, built_from, osm_regions, nuts_fill
                        FROM osm.country WHERE code = 'YY'""").fetchone()
    assert row == ("Wyland", False, "osm_boundary", [], [])


def test_the_load_records_its_extra_extracts(db, tmp_path):
    _load(tmp_path)
    assert db.execute("SELECT extra_urls FROM osm.extract").fetchone()[0] == ["file://extra"]


def test_every_query_in_the_article_runs_as_the_read_only_role(db, tmp_path):
    """The assistant copies these. Each must pass the query proxy's checks and
    run with the proxy's role and search path."""
    _load(tmp_path)
    body = docs.get_article("store-places").body
    queries = [html.unescape(q) for q in re.findall(r"<pre><code>(.*?)</code></pre>", body, re.S)]
    assert len(queries) >= 5
    db.execute("SET search_path = fontem_stats, public")
    db.execute("SET ROLE fontem_reader")
    try:
        for query in queries:
            _validate(query, _SQL_FORBIDDEN, "SQL")
            db.execute(query).fetchall()
    finally:
        db.execute("RESET ROLE")
        db.execute("RESET search_path")


def test_the_article_names_every_table_a_reader_can_query(db, tmp_path):
    _load(tmp_path)
    body = docs.get_article("store-places").body
    tables = [r[0] for r in db.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'osm' AND tablename <> 'extract'")]
    assert sorted(tables) == ["admin_area", "country", "kind_count_nuts", "place"]
    for table in tables:
        assert f"osm.{table}" in body
