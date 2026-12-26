"""The loader's handling of several extracts, and its country list."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,protected-access

from collections import Counter

from src.etl import load_osm_places as loader
from src.etl.load_osm_places import _Extract
from src.osm_etl.countries import reference_countries

from . import osm_fixture


def test_extracts_that_overlap_yield_each_place_once(tmp_path):
    source = osm_fixture.write(tmp_path / "fixture.osm")
    selected, skipped = Counter(), Counter()
    once = list(loader._rows([source], tmp_path, Counter(), Counter(), keep_files=False))
    twice = list(loader._rows([source, source], tmp_path, selected, skipped, keep_files=False))
    assert [(type(r), r.osm_type, r.osm_id) for r in twice] == [
        (type(r), r.osm_type, r.osm_id) for r in once]
    assert selected["r"] == 6             # both extracts were read
    assert not list(tmp_path.glob("selected-*"))


def test_adding_an_extract_changes_what_counts_as_already_loaded():
    europe = _Extract("https://x/europe", "https://m/europe", "aaa")
    canary = _Extract("https://x/canary", "https://x/canary-1", "bbb")
    assert loader._fingerprint([europe]) == "aaa"
    assert loader._fingerprint([canary, europe]) not in ("aaa", "bbb")
    assert loader._fingerprint([canary, europe]) == loader._fingerprint([europe, canary])


def test_countries_use_store_codes_and_the_stores_eu_list():
    by_code = {c.code: c for c in reference_countries()}
    assert (by_code["EL"].iso2, by_code["EL"].name, by_code["EL"].in_eu) == ("GR", "Greece", True)
    assert by_code["FR"].in_eu
    assert by_code["ES"].in_eu
    assert by_code["NL"].in_eu
    assert not by_code["NO"].in_eu
    assert sum(c.in_eu for c in by_code.values()) == 27
    assert by_code["XK"].name is None      # falls back to the NUTS name
