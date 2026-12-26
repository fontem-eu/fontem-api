"""The nightly rank job against a real Postgres.

Runs only with RANKS_PG_TEST_DSN pointing at a disposable database (it drops
the ``search`` schema), e.g.:

    docker run -d -p 55432:5432 -e POSTGRES_PASSWORD=t -e POSTGRES_DB=t \\
        dockerhub.void42.internal/library/postgres:16-alpine
    RANKS_PG_TEST_DSN=postgresql://postgres:t@localhost:55432/t \\
        pytest tests/test_entity_ranks_pg.py
"""
# pylint: disable=redefined-outer-name,missing-function-docstring
from __future__ import annotations

import math
import os

import psycopg
import pytest

from src.data import sitemap_lists
from src.etl import country_contracts, entity_figures, entity_ranks
from src.etl.rank_store import ensure_tables

DSN = os.environ.get("RANKS_PG_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="RANKS_PG_TEST_DSN not set")

#: id -> (country, counts by type, SAME_AS)
_COMPANIES = {
    "c1": ("PRT", {"AWARDED_TO": 10, "LISTED_AS": 1}, ["company:c2"]),
    "c2": ("PRT", {"AWARDED_TO": 3}, ["company:c1"]),
    "c3": ("PRT", {}, ["authority:a1"]),
    "c4": ("PRT", {}, []),
    "c5": ("DEU", {"HAS_WIKI": 1}, []),
}
_AUTHORITIES = {"a1": ("PRT", {"AWARDED": 100}, ["company:c3"])}
_LOBBYISTS = {"l1": ("BEL", {}, []), "l2": ("BEL", {"FILED_BY": 1}, [])}



class _Graph:
    """Answers the job's queries from the dictionaries above, a page at a time."""

    def session(self, **_):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def run(self, query, **params):  # pylint: disable=too-many-return-statements
        if "AS same_as" in query:
            return self._ranked(query, params)
        if query == entity_figures.figures_query(entity_figures.FIGURE_SPECS[0]):
            return self._after(params, [{"id": "c1", "contracts": 10, "value_eur": 7.0},
                                        {"id": "c2", "contracts": 3, "value_eur": 2.0}])
        if query == entity_figures.figures_query(entity_figures.FIGURE_SPECS[1]):
            return self._after(params, [{"id": "a1", "contracts": 100, "value_eur": 50.0}])
        if "UNWIND $clusters" in query:
            # Two records of one company share a contract: 12, not 13.
            return [{"k": c["k"], "contracts": 12, "value_eur": 8.0} for c in params["clusters"]]
        if "ORDER BY eur DESC" in query:
            return [{"id": "base-pt:9", "eur": 9.0}, {"id": "1-2026", "eur": 4.0}]
        if "(l:Listing)" in query:
            return [{"country": "DEU", "id": "c5"}, {"country": "PRT", "id": "c9"},
                    {"country": "PRT", "id": "c1"}]
        if "RETURN a.authority_id AS id" in query:
            return [{"id": "a1"}] if params["code"] == "PRT" else []
        if "detail_description" in query:
            return [{"id": "Q1"}] if params["code"] == "CZE" else []
        raise AssertionError(query)

    @staticmethod
    def _after(params, rows):
        return [r for r in rows if r["id"] > params["after"]][:params["page"]]

    def _ranked(self, query, params):
        kind = (_COMPANIES if "(n:Company)" in query else _AUTHORITIES if "(n:Authority)" in query
                else _LOBBYISTS if "eu-lobbying" in query else {})
        rows = [{"id": key, "country": country, "same_as": same_as,
                 **{f"c{i}": counts.get(t, 0) for i, t in enumerate(entity_ranks.RANK_TYPES)}}
                for key, (country, counts, same_as) in sorted(kind.items())]
        return self._after(params, rows)


@pytest.fixture
def ranked():
    with psycopg.connect(DSN) as conn:
        conn.execute("DROP SCHEMA IF EXISTS search CASCADE")
        ensure_tables(conn)
        entity_ranks.rank(conn, _Graph(), page=2)
        yield conn


def _ranks(conn):
    return {r[0]: r[1:] for r in conn.execute(
        "SELECT entity_id, cluster_id, member_importance, importance, country"
        " FROM search.entity_rank").fetchall()}


def test_a_cluster_is_ranked_by_all_its_records(ranked):
    ranks = _ranks(ranked)
    whole = math.log1p(13) + math.log1p(1)
    assert ranks["c1"][0] == ranks["c2"][0] == "company:c1"
    assert ranks["c1"][2] == ranks["c2"][2] == pytest.approx(whole, abs=1e-4)
    assert ranks["c1"][1] > ranks["c2"][1]
    # A company record of a public body: no link of its own, the body's rank.
    assert ranks["c3"][0] == ranks["a1"][0] == "authority:a1"
    assert (ranks["c3"][1], ranks["c3"][2]) == (0.0, pytest.approx(math.log1p(100), abs=1e-4))


def test_only_what_says_something_is_kept(ranked):
    ranks = _ranks(ranked)
    assert "c4" not in ranks
    assert ranks["c5"][3] == "DEU"
    assert {"l1", "l2"} <= set(ranks)  # every lobbyist


def test_ranking_again_replaces_the_table(ranked):
    entity_ranks.rank(ranked, _Graph(), page=100)
    assert len(_ranks(ranked)) == 7
    left = ranked.execute("SELECT to_regclass('search.rank_stage'),"
                          " to_regclass('search.entity_rank_new')").fetchone()
    assert left == (None, None)


def test_figures_are_the_clusters(ranked):
    entity_figures.figures(ranked, _Graph(), page=100)
    figures = {r[0]: r[1:] for r in ranked.execute(
        "SELECT entity_id, contracts, value_eur FROM search.entity_figures").fetchall()}
    assert figures == {"c1": (12, 8.0), "c2": (12, 8.0), "a1": (100, 50.0)}


def test_the_sitemap_lists(ranked):
    entity_figures.figures(ranked, _Graph(), page=100)
    counts = sitemap_lists.rebuild(ranked, _Graph())
    ranked.commit()
    listed = ranked.execute("SELECT entity_type, country, entity_id FROM search.sitemap_entry"
                            " ORDER BY entity_type, country, pos").fetchall()
    assert listed == [
        ("authority", "PRT", "a1"),
        # c5 has only a Wikidata item (importance ln 2, no contracts): too
        # thin for a listed page. c3 is a public body's company record and
        # carries the body's rank; c1's cluster won 12 contracts.
        ("company", "PRT", "c3"), ("company", "PRT", "c1"),
        ("contract", "PRT", "base-pt:9"), ("contract", "PRT", "1-2026"),
        # Grants with a description, from the graph.
        ("eu_cohesion", "CZE", "Q1"),
        ("eu_lobbying", "", "l2"), ("eu_lobbying", "", "l1"),
        # A listed company passes the same test: c5 is thin, c9 unranked.
        ("listed_company", "PRT", "c1"),
    ]
    assert counts == {"authority": 1, "company": 2, "contract": 2, "eu_cohesion": 1,
                      "eu_lobbying": 2, "listed_company": 1}


def test_the_largest_buyers_and_a_suppliers_records(ranked):
    entity_figures.figures(ranked, _Graph(), page=100)
    top = ranked.execute(country_contracts._TOP_BUYERS,  # pylint: disable=protected-access
                         {"code": "PRT", "top": 5}).fetchall()
    assert top == [("a1", 100, 50.0)]
    records = ranked.execute(country_contracts._CLUSTERS,  # pylint: disable=protected-access
                             {"ids": ["c1", "c5"]}).fetchall()
    assert sorted(records) == [("c1", "c1", "company:c1"), ("c1", "c2", "company:c1"),
                               ("c5", "c5", "c5")]


def test_what_is_there_is_not_made_again(ranked):
    before = ranked.execute("SELECT 'search.job_state'::regclass::oid").fetchone()
    ensure_tables(ranked)
    assert ranked.execute("SELECT 'search.job_state'::regclass::oid").fetchone() == before
    assert ranked.execute("SELECT value ->> 'entities' FROM search.job_state"
                          " WHERE key = 'ranks'").fetchone() == ("7",)
