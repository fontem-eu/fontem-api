"""Loading into PostGIS: NUTS tagging, area reduction, counts, swap.

Needs a scratch PostGIS database in OSM_PG_TEST_DSN (skipped otherwise):
the test drops and recreates the ``osm`` schema there, and adds a test
NUTS region "ZZ001" covering -1..1 degrees, next to any real ones.
"""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import os

import psycopg
import pytest

from src.osm_etl import extract, store

from . import osm_fixture

DSN = os.environ.get("OSM_PG_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="OSM_PG_TEST_DSN not set")

SQUARE = "SRID=4326;MULTIPOLYGON(((-1 -1,1 -1,1 1,-1 1,-1 -1)))"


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
        for code, level, parent in (("ZZ", 0, None), ("ZZ0", 1, "ZZ"),
                                    ("ZZ00", 2, "ZZ0"), ("ZZ001", 3, "ZZ00")):
            conn.execute(
                """INSERT INTO fontem_stats.nuts_region (code, level, name, parent_code,
                       country_code, geometry, nuts_version, valid_from)
                   VALUES (%s, %s, %s, %s, 'ZZ', %s, 'test', '2024-01-01')
                   ON CONFLICT (code) DO NOTHING""",
                (code, level, f"Test {code}", parent, SQUARE))
        yield conn
        conn.execute("DROP SCHEMA IF EXISTS osm CASCADE")
        conn.execute("DELETE FROM fontem_stats.nuts_region WHERE code IN "
                     "('ZZ001', 'ZZ00', 'ZZ0', 'ZZ')")


def _load(tmp_path):
    src = osm_fixture.write(tmp_path / "fixture.osm")
    selected = tmp_path / "selected.osm.pbf"
    extract.select(str(src), str(selected))
    return store.load(DSN, extract.read(str(selected), "flex_mem"),
                      source_url="file://fixture", md5="abc", data_timestamp=None)


def test_load_tags_places_with_nuts_and_reduces_areas_to_points(db, tmp_path):
    result = _load(tmp_path)
    assert (result.places, result.admin_areas) == (7, 1)
    nuts = dict(db.execute("SELECT osm_id, nuts3 FROM osm.place WHERE osm_type = 'n'"))
    assert nuts[1] == "ZZ001"
    assert nuts[9] == "ZZ001"      # 0.01 deg outside: the nearest region
    assert nuts[50] is None        # 4 deg outside: none
    assert result.places_without_nuts == 1
    geom_type, area = db.execute(
        "SELECT GeometryType(geom), area_m2 FROM osm.place WHERE osm_type = 'w'").fetchone()
    # A point, and the outline's size: 0.01 x 0.01 deg at the equator.
    assert geom_type == "POINT" and 1.2e6 < area < 1.3e6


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
