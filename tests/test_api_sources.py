"""Tests for /sources: every data source the platform uses, credited."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import pytest

from src.api.routers import sources as src
from src.etl.other_sources import OTHER_SOURCES
from src.etl.registry import discover
from tests.dishka_fixtures import cleanup_dishka, make_test_client

REFERENCE_KEYS = {"name", "publisher", "maintainer", "url", "licence", "licence_url", "citation"}
DESCRIBED = [*discover(), *OTHER_SOURCES]


@pytest.fixture
def api():
    yield make_test_client()
    cleanup_dishka()


@pytest.mark.parametrize("described", DESCRIBED, ids=lambda d: d.producer)
def test_every_source_says_what_it_is_used_for_and_whom_to_credit(described):
    """A loader or source without a use or a credited reference fails here,
    so the public page cannot leave one out."""
    assert described.use.strip(), described.producer
    assert described.references, described.producer
    for ref in described.references:
        assert set(ref) <= REFERENCE_KEYS, (described.producer, set(ref) - REFERENCE_KEYS)
        assert ref.get("name"), (described.producer, ref)
        assert ref.get("publisher"), (described.producer, ref)
        assert ref.get("url", "").startswith(("https://", "http://")), (described.producer, ref)
        if ref.get("licence_url"):
            assert ref.get("licence"), (described.producer, ref)


def test_the_endpoint_lists_every_described_source_grouped_by_theme(api):
    body = api.get("/sources").json()
    producers = [s["producer"] for s in body["sources"]]
    assert sorted(producers) == sorted(d.producer for d in DESCRIBED)
    assert len(set(producers)) == len(producers)
    ranks = [body["themes"].index(s["theme"]) for s in body["sources"]]
    assert ranks == sorted(ranks)
    assert all(s["theme"] in body["themes"] for s in body["sources"])


def test_a_source_carries_the_citation_its_publisher_asks_for(api):
    """UCDP asks for its articles, COW for its article of record, DB-IP for
    a link back; the page has to show them as written."""
    by_producer = {s["producer"]: s for s in api.get("/sources").json()["sources"]}
    conflicts = {r["name"]: r for r in by_producer["load_conflicts"]["references"]}
    ucdp = conflicts["UCDP/PRIO Armed Conflict Dataset, version 26.1"]
    assert ucdp["licence"] == "CC BY 4.0"
    assert "Armed Conflict 1946-2001: A New Dataset" in ucdp["citation"]
    assert "Conflict Management and Peace Science 16:89-97" in \
        conflicts["Territorial Change, v6 (1816–2018)"]["citation"]
    assert by_producer["geoip"]["references"][0]["citation"] == "IP Geolocation by DB-IP"
    assert by_producer["stats_gisco_nuts"]["references"][0]["citation"] == \
        "© EuroGeographics for the administrative boundaries"


def test_the_legislative_jobs_are_described():
    assert {"mirror_cellar", "sanctions_regimes"} <= {d.producer for d in discover()}


def test_reading_is_cached_per_process():
    src._sources.cache_clear()  # pylint: disable=protected-access
    first = src.list_sources()["sources"]
    assert src.list_sources()["sources"] is first
