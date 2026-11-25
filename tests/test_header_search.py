"""The header search box's suggestions (GET /search) come back quickly.

The box asks on every pause in typing. Its graph branches used to run one
after another in one session; they run side by side now, and an answer is
reused for a few minutes (and by the browser for one).
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from src.api.routers import contracts
from tests.dishka_fixtures import cleanup_dishka, make_test_client


def _company(gid: str) -> dict:
    return {"gmr_id": gid, "name": f"NVIDIA {gid}", "country": "USA", "ticker": None,
            "exchange": None, "currency": None, "is_active": None, "rank": 2}


class _Graph:
    """A Neo4jClient whose sessions answer by query; it counts the queries."""

    def __init__(self, answer) -> None:
        self.answer = answer
        self.queries = 0
        self._lock = threading.Lock()

    def session(self, **_config):
        graph = self

        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def run(self, cypher, **params):
                with graph._lock:  # pylint: disable=protected-access
                    graph.queries += 1
                result = MagicMock()
                result.data.return_value = graph.answer(cypher, params)
                return result
        return _Session()


def _answer(cypher, params):
    """Companies with contracts a, b; cohesion beneficiaries b, c, d. As the
    queries do, leave out `seen` and stop at `remaining`."""
    found = []
    if "AWARDED_TO" in cypher:
        found = [_company("a"), _company("b")]
    elif "eu-cohesion" in cypher:
        found = [_company("b"), _company("c"), _company("d")]
    return [c for c in found if c["gmr_id"] not in params.get("seen", [])][
        :params.get("remaining", len(found))]


@pytest.fixture()
def search():
    def _client(graph):
        return make_test_client(contract_source=MagicMock(), neo4j_client=graph)
    yield _client
    cleanup_dishka()
    contracts._SEARCH_CACHE.clear()  # pylint: disable=protected-access


def test_an_answer_is_reused_for_the_same_query_in_any_case_or_spacing(search, monkeypatch):
    monkeypatch.setenv("SEARCH_CACHE_SECONDS", "300")
    graph = _Graph(_answer)
    client = search(graph)
    first = client.get("/search?q=Nvidia")
    asked = graph.queries
    again = client.get("/search?q=%20nvidia%20")
    assert asked > 0
    assert graph.queries == asked
    assert (first.json()["cached"], again.json()["cached"]) == (False, True)
    assert again.json()["companies"] == first.json()["companies"]
    assert again.json()["query"] == " nvidia "
    assert again.headers["cache-control"] == "public, max-age=60"


def test_the_graph_branches_run_side_by_side(search):
    """The authority and lobbyist branches each wait for the other: one
    after the other, the first would wait forever (and fail)."""
    both = threading.Barrier(2, timeout=5)

    def answer(cypher, params):
        if "authority_name_ft" in cypher or "lobbyist_name_ft" in cypher:
            both.wait()
        return _answer(cypher, params)
    resp = search(_Graph(answer)).get("/search?q=nvidia")
    assert resp.status_code == 200
    assert resp.json()["timing_ms"]["total"] >= 0


def test_cohesion_fills_what_procurement_leaves_without_repeating_it(search):
    """In parallel the cohesion branch can't exclude procurement's companies
    in its query; the answer must still be the one it was in sequence."""
    resp = search(_Graph(_answer)).get("/search?q=nvidia&limit=3")
    assert [c["gmr_id"] for c in resp.json()["companies"]] == ["a", "b", "c"]
