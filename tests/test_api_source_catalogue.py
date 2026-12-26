"""GET /catalogue/sources: the source catalogue as the graph holds it, for
the Catalogue page (owner's decision of 2026-12-05)."""
# pylint: disable=missing-function-docstring,protected-access,redefined-outer-name
from __future__ import annotations

import pytest

from src.api.routers import source_catalogue as sc
from tests.dishka_fixtures import cleanup_dishka, make_test_client

SOURCES = [
    {"source": {"source_id": "eu-ted", "name": "TED Contracts", "scope": "eu",
                "status": "loaded", "theme": "procurement",
                "last_loaded_at": "2026-12-05T06:00:00+00:00"},
     "category": None, "country_name": None},
    {"source": {"source_id": "lv-company-register", "name": "Latvian Register of Enterprises",
                "scope": "national", "status": "loaded", "country": "LVA",
                "theme": "corporate", "issue": "fontem/gitops#767"},
     "category": "company_register", "country_name": "Latvia"},
    {"source": {"source_id": "fr-company-register", "name": "RNE", "scope": "national",
                "status": "planned", "country": "FRA", "theme": "corporate"},
     "category": "company_register", "country_name": "France"},
    {"source": {"source_id": "us-edgar-companies", "name": "US Companies (EDGAR)",
                "scope": "national", "status": "loaded", "country": "USA"},
     "category": "securities_filings", "country_name": "United States"},
]
CATEGORIES = [
    {"category": {"category_id": "company_register", "name": "National company register",
                  "description": "Companies and officers.", "theme": "corporate"}},
    {"category": {"category_id": "securities_filings", "name": "Securities regulator filings"}},
]


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def data(self):
        return list(self._rows)


class _Session:
    def __init__(self, sources=(), categories=()):
        self.sources, self.categories, self.queries = list(sources), list(categories), 0

    def run(self, query, **_params):
        self.queries += 1
        return _Result(self.categories if "SourceCategory) RETURN" in query else self.sources)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Neo4j:
    def __init__(self, session):
        self._session = session

    def session(self):
        return self._session


@pytest.fixture(autouse=True)
def _fresh_cache():
    sc._cache.clear()
    yield
    sc._cache.clear()


@pytest.fixture
def api():
    def make(session):
        return make_test_client(neo4j_client=_Neo4j(session))
    yield make
    cleanup_dishka()


def test_worldwide_and_eu_sources_are_listed_on_their_own():
    out = sc.assemble(SOURCES, CATEGORIES)
    assert [s["source_id"] for s in out["sources"]] == ["eu-ted"]


def test_a_category_lists_its_instances_by_country():
    out = sc.assemble(SOURCES, CATEGORIES)
    reg = next(c for c in out["categories"] if c["category_id"] == "company_register")
    assert [(i["country"], i["country_name"], i["status"]) for i in reg["instances"]] == [
        ("FRA", "France", "planned"), ("LVA", "Latvia", "loaded")]


def test_the_backlog_reference_stays_internal():
    out = sc.assemble(SOURCES, CATEGORIES)
    reg = next(c for c in out["categories"] if c["category_id"] == "company_register")
    assert all("issue" not in i for i in reg["instances"])


def test_every_member_state_is_offered_with_its_name():
    out = sc.assemble(SOURCES, CATEGORIES)
    codes = [m["code"] for m in out["member_states"]]
    assert len(codes) == 27
    assert "FRA" in codes
    assert "USA" not in codes
    assert next(m for m in out["member_states"] if m["code"] == "LVA")["name"] == "Latvia"


def test_counts_by_status_cover_every_source():
    out = sc.assemble(SOURCES, CATEGORIES)
    assert out["counts"] == {"loaded": 3, "planned": 1}


def test_the_endpoint_answers_and_caches(api):
    session = _Session(SOURCES, CATEGORIES)
    client = api(session)
    first = client.get("/catalogue/sources")
    assert first.status_code == 200
    assert first.json()["counts"]["loaded"] == 3
    client.get("/catalogue/sources")
    assert session.queries == 2  # one call's two queries; the second call is cached


def test_an_empty_graph_answers_with_an_empty_catalogue_not_an_error(api):
    out = api(_Session()).get("/catalogue/sources").json()
    assert out["sources"] == []
    assert out["categories"] == []
    assert out["counts"] == {}
