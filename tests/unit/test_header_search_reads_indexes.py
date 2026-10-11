"""The header search no longer reads whole labels to answer a keystroke.

Every keystroke in the header search box is a GET /search. It used to answer
three of its questions by reading every node of a label and filtering with
`toLower(...) CONTAINS`, which no index can serve:

  * listed companies: all 120,877 :Listing nodes, then each one's company
    and its name — 605,081 db accesses for "Apple";
  * authorities: all 67,016 :Authority names — 134,033;
  * lobbyists: all 17,663 :Lobbyist nodes — 52,990 — for `name`, `acronym`
    and `tr_id`, properties no lobbyist has, so it never found one.

On a warm page cache that is ~0.3 s. The shared graph is 41G on NFS behind a
6G page cache, so those pages are routinely evicted, and a cold read costs
~50 microseconds a db access (measured 2026-10-11: the same "bank" candidate
query took 1,463 ms on first touch and 18 ms warm). The first search after a
quiet spell therefore took about ten seconds, and SEARCH-04 — the gate's
first search — failed its first attempt in four of the seventeen promote
runs of 2026-10-09..11. Always against testing, never on the retry, and
never in an attest-staging run: that one follows fifteen minutes later and
finds the cache the promote run warmed.

Listed companies now come from an in-memory directory (see
test_listed_companies.py); authorities and lobbyists from name indexes that
read a bounded number of candidates.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import pathlib
import re
from unittest.mock import MagicMock

import pytest

from src.api import graph_schema
from src.api.listed_companies import ListedCompanies
from src.api.routers import contracts
from tests.dishka_fixtures import cleanup_dishka, make_test_client

LISTED_SCAN = "MATCH (c:Company)-[:LISTED_AS]->(l:Listing) WHERE"
APPLE = {"gmr_id": "g-aapl", "name": "Apple Inc.", "country": "US", "ticker": "AAPL",
         "exchange": "US", "currency": "USD"}


class _Graph:
    """A Neo4j stand-in that answers each statement on its own merits and
    remembers what it was asked."""

    def __init__(self, answer=lambda statement, params: []):
        self.calls: list[tuple[str, dict]] = []
        self._answer = answer

    def session(self):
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

    def statements(self):
        return [statement for statement, _ in self.calls]


def _directory(rows=(APPLE,)):
    directory = ListedCompanies()
    directory.refresh(_Graph(lambda statement, params: list(rows)))
    return directory


def _search(graph, q, directory=None, **params):
    client = make_test_client(neo4j_client=graph, contract_source=MagicMock(),
                              listed_companies=directory or _directory())
    try:
        response = client.get("/search", params={"q": q, **params})
        assert response.status_code == 200, response.text
        return response.json()
    finally:
        cleanup_dishka()


def _fulltext_indexes(statement):
    return re.findall(r"db\.index\.fulltext\.queryNodes\('(\w+)'", statement)


# ── the measured cause ─────────────────────────────────────────
@pytest.mark.parametrize("scan", [
    LISTED_SCAN,
    "MATCH (a:Authority) WHERE",
    "MATCH (l:Lobbyist) WHERE",
])
def test_a_search_never_reads_a_whole_label_to_filter_it(scan):
    graph = _Graph()
    _search(graph, "Apple")
    assert graph.calls
    assert not [s for s in graph.statements() if scan in s], (
        f"'{scan}' reads every node of the label on every keystroke")


def test_authorities_and_lobbyists_are_looked_up_by_their_name_indexes():
    graph = _Graph()
    _search(graph, "Apple")
    used = {name for s in graph.statements() for name in _fulltext_indexes(s)}
    assert {graph_schema.AUTHORITY_NAME_FULLTEXT, graph_schema.LOBBYIST_NAME_FULLTEXT} <= used


@pytest.mark.parametrize("index", [graph_schema.AUTHORITY_NAME_FULLTEXT,
                                   graph_schema.LOBBYIST_NAME_FULLTEXT])
def test_a_name_index_lookup_reads_a_bounded_number_of_candidates(index):
    """"a" matches most of any name index. A lookup that returns them all
    has only moved the scan into Lucene."""
    graph = _Graph()
    _search(graph, "a")
    (statement, params), = [(s, p) for s, p in graph.calls if index in s]
    assert "{limit: $candidates}" in statement, statement
    assert 0 < params["candidates"] <= 1_000


# ── what the user sees ─────────────────────────────────────────
def test_apple_is_answered_from_the_listed_directory_without_the_graph():
    graph = _Graph()
    found = _search(graph, "Apple")["companies"]
    assert found[0]["ticker"] == "AAPL"
    assert "rank" not in found[0]
    assert not [s for s in graph.statements() if "LISTED_AS" in s]


def test_until_the_directory_has_loaded_the_graph_answers():
    """A process seconds old has no directory yet. It must still answer, and
    correctly — slowly is the price, not "no listed company is called that"."""
    def answer(statement, params):
        del params
        return [{**APPLE, "is_active": True, "rank": 2}] if LISTED_SCAN in statement else []

    graph = _Graph(answer)
    found = _search(graph, "Apple", directory=ListedCompanies())["companies"]
    assert found[0]["ticker"] == "AAPL"
    assert [s for s in graph.statements() if LISTED_SCAN in s]


def test_lobbyists_are_found_by_the_name_they_registered_under():
    """The branch asked for `name`, `acronym` and `tr_id`. Present on zero of
    17,663 lobbyists in the shared graph, so the search never found one.
    The register's fields are `detail_name` and `detail_acronym`, and the
    only identifier is `disclosure_id` — the one /lobbyists/{id} takes."""
    row = {"disclosure_id": "854718349128-48", "name": "Arnika, z.s.",
           "acronym": "Arnika", "country": "CZ", "category": "NGO",
           "ep_passes": 0, "cost_max": None}

    def answer(statement, params):
        del params
        return [row] if graph_schema.LOBBYIST_NAME_FULLTEXT in statement else []

    graph = _Graph(answer)
    (found,) = _search(graph, "arnika")["lobbyists"]
    assert found["disclosure_id"] == "854718349128-48"
    (statement,) = [s for s in graph.statements()
                    if graph_schema.LOBBYIST_NAME_FULLTEXT in s]
    assert "l.detail_name" in statement and "l.detail_acronym" in statement
    assert "l.tr_id" not in statement


def test_punctuation_alone_asks_no_index_anything():
    """Lucene rejects an empty query outright; the branch is skipped instead."""
    graph = _Graph()
    body = _search(graph, "***")
    assert not [s for s in graph.statements() if _fulltext_indexes(s)]
    assert body["authorities"] == [] and body["lobbyists"] == []


# ── the indexes have to exist wherever the API runs ────────────
def test_every_index_the_search_reads_is_declared_where_the_api_creates_it():
    """company_name_ft existed only in production once, created by hand, and
    the first deploy that used it returned nothing everywhere else."""
    body = pathlib.Path(contracts.__file__).read_text("utf-8")
    statements = " ".join(graph_schema._STATEMENTS)  # noqa: SLF001  pylint: disable=protected-access
    names = set(re.findall(r"queryNodes\('(\w+)'", body)) | {
        getattr(graph_schema, n) for n in re.findall(r"graph_schema\.([A-Z_]+_FULLTEXT)", body)}
    assert names >= {graph_schema.COMPANY_NAME_FULLTEXT,
                     graph_schema.AUTHORITY_NAME_FULLTEXT,
                     graph_schema.LOBBYIST_NAME_FULLTEXT}
    for name in names:
        assert f"FULLTEXT INDEX {name} IF NOT EXISTS" in statements, name


def test_the_name_indexes_cover_the_properties_the_search_matches_on():
    statements = " ".join(graph_schema._STATEMENTS)  # noqa: SLF001  pylint: disable=protected-access
    assert "FOR (a:Authority) ON EACH [a.name]" in statements
    assert "FOR (l:Lobbyist) ON EACH [l.detail_name, l.detail_acronym]" in statements
