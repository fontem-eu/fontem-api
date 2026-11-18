"""The two pyosmium passes over a tiny OSM file."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

from collections import Counter

import pytest

from src.osm_etl import extract
from src.osm_etl.extract import AdminArea, Place

from . import osm_fixture


@pytest.fixture
def rows(tmp_path):
    src = osm_fixture.write(tmp_path / "fixture.osm")
    selected = tmp_path / "selected.osm.pbf"
    counts = extract.select(str(src), str(selected))
    return counts, list(extract.read(str(selected), "flex_mem"))


def test_select_keeps_places_and_boundaries_and_drops_the_rest(rows):
    counts, _ = rows
    # Nodes 1, 2, 6, 8, 9, 50; the supermarket's outline; three boundaries.
    assert counts == Counter({"n": 6, "w": 1, "r": 3})


def test_read_yields_point_places_with_all_their_kinds(rows):
    _, out = rows
    places = {(p.osm_type, p.osm_id): p for p in out if isinstance(p, Place)}
    assert places[("n", 1)].kinds == ["amenity=cafe"]
    assert places[("n", 1)].name == "Café A"
    assert places[("n", 6)].kinds == ["amenity=cafe", "amenity=bar"]
    assert places[("n", 8)].tags["product"] == "batteries"
    # WKB point: byte order, then type 1.
    assert places[("n", 1)].wkb.startswith("0101000000")


def test_read_turns_a_closed_way_into_an_area_place(rows):
    _, out = rows
    market = [p for p in out if isinstance(p, Place) and p.osm_type == "w"]
    assert [(m.osm_id, m.kinds, m.name) for m in market] == [
        (10, ["shop=supermarket"], "Market")]
    assert market[0].wkb.startswith("0106000000")    # multipolygon


def test_read_yields_the_municipality_as_an_admin_area(rows):
    _, out = rows
    areas = [a for a in out if isinstance(a, AdminArea)]
    assert sorted((a.osm_type, a.osm_id, a.admin_level, a.name) for a in areas) == [
        ("r", 100, 8, "Testville"), ("r", 101, 4, "Region A"), ("r", 102, 2, "Wyland")]


def test_nothing_else_becomes_a_place(rows):
    _, out = rows
    ids = {(p.osm_type, p.osm_id) for p in out if isinstance(p, Place)}
    assert ids == {("n", 1), ("n", 2), ("n", 6), ("n", 8), ("n", 9), ("n", 50),
                   ("w", 10)}
