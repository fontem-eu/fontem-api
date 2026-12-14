"""GET /search/results where the stores answer themselves."""
# pylint: disable=missing-function-docstring,redefined-outer-name,too-few-public-methods
import psycopg
import pytest

from src.api import graph_schema
from src.search.graph import index_statements
from src.search.model import Filters
from src.search.service import Answer
from tests.dishka_fixtures import make_test_client


class _Search:
    """Three results for anything, remembering what was asked."""

    def __init__(self):
        self.asked = []
        self.results = [
            {"type": "dataset", "id": "crim_off_cat", "title": "Recorded offences", "subtitle": "",
             "context": "", "country": None, "date": None, "score": 1.7, "meta": {},
             "matched": "Rape"},
            {"type": "company", "id": "c1", "title": "Acme", "subtitle": "", "context": "",
             "country": "PRT", "date": None, "score": 1.2, "meta": {}},
            {"type": "petition", "id": "p1", "title": "Ban it", "subtitle": "", "context": "",
             "country": None, "date": None, "score": 0.9, "meta": {}},
        ]

    def search(self, asked):
        self.asked.append(asked)
        return Answer(results=self.results, counts={"company": 1}, partial=["contract"],
                      timing_ms={"total": 12.0})


class _Cards:
    """The register cards of one petition."""

    def get_register_cards(self, _lang, petition_ids=None, lobbyist_ids=None):
        assert not lobbyist_ids
        return {"petitions": {p: {"title": "Proibir", "summary": "Resumo"} for p in petition_ids}}


@pytest.fixture
def stores(monkeypatch):
    monkeypatch.setenv(graph_schema.SEARCH_ENGINE_ENV, "stores")
    for name in ("SEARCH_DATABASE_URL", "EVENTS_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    search = _Search()
    return make_test_client(search=search, contract_source=_Cards()), search


def test_the_envelope_is_the_one_the_page_reads(stores):
    client, _ = stores
    body = client.get("/search/results", params={"q": "rape", "lang": "pt"}).json()
    assert body["mode"] == "stores" and body["partial"] == ["contract"]
    assert [r["id"] for r in body["results"]] == ["crim_off_cat", "c1", "p1"]
    assert body["counts"] == {"company": 1} and body["has_more"] is False
    assert body["results"][2]["title"] == "Proibir"
    assert body["results"][2]["title_original"] == "Ban it"


def test_pages_are_cut_out_of_one_answer_and_leave_it_as_it_was(stores):
    client, search = stores
    first = client.get("/search/results", params={"q": "x", "limit": 2}).json()
    rest = client.get("/search/results", params={"q": "x", "limit": 2, "offset": 2}).json()
    assert (len(first["results"]), first["has_more"]) == (2, True)
    assert (len(rest["results"]), rest["has_more"]) == (1, False)
    assert search.results[2]["title"] == "Ban it"


def test_what_is_asked(stores):
    client, search = stores
    client.get("/search/results", params={
        "q": "x", "types": "company, contract", "country": "prt", "nuts": "PT",
        "date_from": "2024-01-01", "near": "PT170", "lang": "pt"})
    asked = search.asked[0]
    assert asked.types == ("company", "contract")
    assert asked.filters == Filters(country="PRT", nuts="PT", nuts_country="PRT",
                                    date_from="2024-01-01")
    assert asked.near.country == "PRT" and "PT170" in asked.near.level3


def test_a_country_that_is_no_code_cannot_reach_the_query(stores):
    client, search = stores
    client.get("/search/results", params={"q": "x", "country": '*:"'})
    assert search.asked[0].filters.country == "none"


def test_figures_are_optional(stores, monkeypatch):
    client, _ = stores
    monkeypatch.setenv("SEARCH_DATABASE_URL", "postgresql://x:x@localhost:1/x")

    def down(*_args, **_kwargs):
        raise psycopg.OperationalError("down")
    monkeypatch.setattr(psycopg, "connect", down)
    assert client.get("/search/results", params={"q": "x"}).status_code == 200


def test_the_indexes_are_created_only_where_the_engine_is_on(monkeypatch):
    class _Session:
        ran = []

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def run(self, statement):
            self.ran.append(statement)

    class _Neo4j:
        def session(self):
            return _Session()

    monkeypatch.setenv(graph_schema.SEARCH_ENGINE_ENV, "lexicon")
    assert not set(index_statements()) & set(graph_schema.ensure_indexes(_Neo4j()))
    monkeypatch.setenv(graph_schema.SEARCH_ENGINE_ENV, "stores")
    assert set(index_statements()) <= set(graph_schema.ensure_indexes(_Neo4j()))


@pytest.mark.parametrize("result,lang,url", [
    ({"type": "politician", "id": "101585", "meta": {"is_member": True}}, "pt",
     "https://www.europarl.europa.eu/meps/pt/101585"),
    ({"type": "politician", "id": "7", "meta": {"role": "Commissioner"}}, "pt", None),
    ({"type": "debate", "id": "d", "meta": {"report_id": "CRE-9-2023-03-16-ITM-012"}}, "pt",
     "https://www.europarl.europa.eu/doceo/document/CRE-9-2023-03-16-ITM-012_PT.html"),
    ({"type": "procedure", "id": "p", "meta": {"label": "2025/0419(COD)"}}, "pt",
     "https://oeil.europarl.europa.eu/oeil/en/procedure-file?reference=2025/0419(COD)"),
    ({"type": "company", "id": "c", "meta": {}}, "pt", None),
])
def test_a_parliament_result_opens_on_the_parliaments_site(stores, result, lang, url):
    client, search = stores
    search.results = [{"title": "T", "subtitle": "", "context": "", "country": None, "date": None,
                       "score": 1.0, **result}]
    body = client.get("/search/results", params={"q": "x", "lang": lang}).json()
    assert body["results"][0]["meta"].get("url") == url
