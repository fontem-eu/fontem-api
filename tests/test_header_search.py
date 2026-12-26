"""The header search box's suggestions (GET /search).

Listed companies come first, from an in-memory directory. Everything else
comes from the search page's indexes (src/search), asked with the last word
still being typed. The box asks on every pause in typing, so an answer is
reused for a few minutes (and by the browser for one).

The five graph branches this replaced included a scan of every :Person on
each keystroke that never matched anyone: it read ``first_name + ' ' +
name`` where ``name`` already is the whole name, and returned a
``person_id`` that no person has.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name,too-few-public-methods
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from src.api.listed_companies import ListedCompanies
from src.api.routers import contracts
from src.search.service import Answer
from tests.dishka_fixtures import cleanup_dishka, make_test_client

LISTED_SCAN = "MATCH (c:Company)-[:LISTED_AS]->(l:Listing) WHERE"
APPLE = {"gmr_id": "g-aapl", "name": "Apple Inc.", "country": "US", "ticker": "AAPL",
         "exchange": "US", "currency": "USD"}


def _card(kind: str, ident: str, title: str, **extra) -> dict:
    return {"type": kind, "id": ident, "title": title, "subtitle": "", "context": "",
            "country": extra.pop("country", None), "date": None, "score": 1.0,
            "meta": extra.pop("meta", {}), **extra}


class _Search:
    """The search page's service: answers with the cards it was given and
    remembers what it was asked."""

    def __init__(self, cards=(), partial=()):
        self.cards = list(cards)
        self.partial = list(partial)
        self.asked = []

    def search(self, asked):
        self.asked.append(asked)
        return Answer(results=self.cards, counts={}, partial=self.partial, timing_ms={})


class _Graph:
    """A Neo4j stand-in that answers each statement on its own merits and
    remembers what it was asked."""

    def __init__(self, answer=lambda statement, params: []):
        self.calls: list[tuple[str, dict]] = []
        self._answer = answer

    def session(self, **_config):
        graph = self

        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def run(self, statement, **params):
                graph.calls.append((statement, params))
                result = MagicMock()
                result.data.return_value = graph._answer(statement, params)  # pylint: disable=protected-access
                return result

        return _Session()


def _directory(rows=(APPLE,)):
    directory = ListedCompanies()
    directory.refresh(_Graph(lambda statement, params: list(rows)))
    return directory


@pytest.fixture
def header():
    """GET /search with a fake search service, graph and directory."""
    def ask(q, search=None, graph=None, directory=None, **params):
        client = make_test_client(
            neo4j_client=graph or _Graph(), contract_source=MagicMock(),
            listed_companies=directory or _directory(), search=search or _Search())
        response = client.get("/search", params={"q": q, **params})
        assert response.status_code == 200, response.text
        return response.json()
    yield ask
    cleanup_dishka()
    contracts._SEARCH_CACHE.clear()  # pylint: disable=protected-access


# ── what the search page's indexes are asked ────────────────────
def test_the_suggestions_are_asked_of_the_search_page_with_the_last_word_being_typed(header):
    search = _Search()
    header("siemens mob", search=search, lang="de", limit=7)
    assert len(search.asked) == 1
    asked = search.asked[0]
    assert asked.typing is True
    assert asked.query == "siemens mob"
    assert asked.lang == "de"
    assert asked.limit == 7
    assert set(asked.types) == {"company", "authority", "person", "politician", "eu_lobbying"}


def test_the_graph_is_not_read_once_the_directory_has_loaded(header):
    graph = _Graph()
    header("Apple", graph=graph)
    assert not graph.calls


def test_until_the_directory_has_loaded_the_graph_answers(header):
    """A process seconds old has no directory yet. It must still answer, and
    correctly: slowly is the price, not "no listed company is called that"."""
    def answer(statement, params):
        del params
        return [{**APPLE, "is_active": True, "rank": 2}] if LISTED_SCAN in statement else []

    graph = _Graph(answer)
    (found,) = header("Apple", graph=graph, directory=ListedCompanies())["companies"]
    assert found["ticker"] == "AAPL"
    assert "rank" not in found
    assert [s for s, _ in graph.calls if LISTED_SCAN in s]


# ── what the reader is offered ─────────────────────────────────
def test_listed_companies_come_first_and_are_not_offered_twice(header):
    search = _Search([_card("company", "g-aapl", "Apple Inc."),
                      _card("company", "g-hosp", "Apple Hospitality REIT", country="USA")])
    companies = header("Apple", search=search)["companies"]
    assert [c["gmr_id"] for c in companies] == ["g-aapl", "g-hosp"]
    assert companies[0]["ticker"] == "AAPL"
    assert companies[1]["ticker"] is None


def test_companies_stop_at_the_limit_listed_ones_included(header):
    search = _Search([_card("company", f"g-{i}", f"Apple {i}") for i in range(5)])
    companies = header("Apple", search=search, limit=3)["companies"]
    assert [c["gmr_id"] for c in companies] == ["g-aapl", "g-0", "g-1"]


def test_a_person_is_named_once_and_found_by_the_id_the_graph_takes(header):
    search = _Search([_card("person", "gmr-p1", "Modris Daugste", country="LVA")])
    (person,) = header("modris", search=search)["persons"]
    assert person == {"person_id": "gmr-p1", "name": "Modris Daugste", "country": "LVA"}


def test_members_of_parliament_and_lobbyists_are_offered_too(header):
    search = _Search([
        _card("politician", "124813", "Kinga Gál", country="HUN",
              meta={"in_office": True, "party": "Fidesz"}),
        _card("eu_lobbying", "854718349128-48", "Arnika, z.s.", country="CZ")])
    found = header("gal", search=search)
    (politician,) = found["politicians"]
    assert politician["person_id"] == "124813"
    assert politician["in_office"] is True
    (lobbyist,) = found["lobbyists"]
    assert lobbyist == {"disclosure_id": "854718349128-48", "name": "Arnika, z.s.",
                        "country": "CZ"}


def test_a_public_body_shows_its_translation_beside_the_published_name(header):
    search = _Search([_card("authority", "auth-rsd", "Straßen- und Autobahndirektion",
                            title_original="Ředitelství silnic a dálnic", country="CZE"),
                      _card("authority", "auth-x", "Ministère de la justice", country="FRA")])
    first, second = header("silnic", search=search, lang="de")["authorities"]
    assert first["name"] == "Straßen- und Autobahndirektion"
    assert first["name_original"] == "Ředitelství silnic a dálnic"
    assert second["name_original"] is None


def test_a_kind_that_did_not_answer_is_said(header):
    assert header("a", search=_Search(partial=["person"]))["partial"] == ["person"]


@pytest.mark.parametrize("term", ["***", "&&&", "()", ") OR (1=1"])
def test_punctuation_and_query_syntax_are_answered_not_refused(header, term):
    found = header(term)
    assert found["authorities"] == []
    assert found["persons"] == []


# ── how often it asks ──────────────────────────────────────────
def test_an_answer_is_reused_for_the_same_query_in_any_case_or_spacing(header, monkeypatch):
    monkeypatch.setenv(contracts.SEARCH_CACHE_SECONDS_ENV, "300")
    search = _Search([_card("company", "g-n", "NVIDIA")])
    first = header("Nvidia", search=search)
    again = header(" nvidia ", search=search)
    assert len(search.asked) == 1
    assert first["cached"] is False
    assert again["cached"] is True


def test_the_browser_may_reuse_an_answer_for_a_minute():
    client = make_test_client(neo4j_client=_Graph(), contract_source=MagicMock(),
                              listed_companies=_directory(), search=_Search())
    try:
        response = client.get("/search", params={"q": "nvidia"})
        assert response.headers["Cache-Control"] == "public, max-age=60"
    finally:
        cleanup_dishka()
        contracts._SEARCH_CACHE.clear()  # pylint: disable=protected-access


def test_an_empty_query_is_refused():
    client = make_test_client(contract_source=MagicMock(), search=_Search())
    try:
        assert client.get("/search", params={"q": ""}).status_code == 422
    finally:
        cleanup_dishka()
