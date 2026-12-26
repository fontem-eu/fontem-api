"""The nightly rank job: the score, the clusters, the queries, the steps.

What it does against Postgres is covered by tests/test_entity_ranks_pg.py,
which runs against a real database.
"""
# pylint: disable=protected-access,redefined-outer-name
from __future__ import annotations

import math

import pytest
from neo4j.exceptions import Neo4jError

from src.data import sitemap_lists
from src.etl import entity_ranks as sr


def test_importance_is_breadth_not_volume():
    # DZ Bank: 47,000 listed instruments and little else...
    one_kind = sr.importance([47_000])
    # ...counts for less than Erste Group: 926 listings, 136 group links,
    # 4 annual reports, a filing and a Wikidata item.
    many_kinds = sr.importance([926, 136, 4, 1, 1])
    assert many_kinds > one_kind
    assert sr.importance([]) == 0
    assert sr.importance([0, 0]) == 0
    assert sr.importance([1]) == pytest.approx(math.log(2))


def test_union_find_groups_and_names_a_cluster_by_its_least_key():
    uf = sr.UnionFind()
    uf.union("company:c", "company:b")
    uf.union("company:b", "company:a")
    uf.union("authority:y", "authority:x")
    clusters = dict(uf.clusters())
    assert clusters == {
        "company:a": "company:a", "company:b": "company:a", "company:c": "company:a",
        "authority:x": "authority:x", "authority:y": "authority:x",
    }


def test_union_find_is_order_independent():
    edges = [("company:3", "company:1"), ("company:2", "company:4"), ("company:4", "company:3")]
    results = set()
    for order in (edges, list(reversed(edges)), edges[1:] + edges[:1]):
        uf = sr.UnionFind()
        for a, b in order:
            uf.union(a, b)
            uf.union(b, a)  # pylint: disable=arguments-out-of-order  # read from both ends
        results.add(tuple(sorted(uf.clusters())))
    assert len(results) == 1
    assert {cluster for _, cluster in next(iter(results))} == {"company:1"}


def test_singletons_are_not_clusters():
    uf = sr.UnionFind()
    uf.union("company:a", "company:a")
    assert dict(uf.clusters()) in ({}, {"company:a": "company:a"})
    assert uf.find("company:zzz") == "company:zzz"


def test_page_query_counts_every_rank_type_and_pages_by_key():
    query = sr.page_query(sr.SPECS[0])
    for link in sr.RANK_TYPES:
        assert f"(n)-[:{link}]-()" in query
    assert "n.gmr_id > $after" in query
    assert "ORDER BY n.gmr_id LIMIT $page" in query
    assert "(n)-[:SAME_AS]-(m)" in query
    assert "'authority:' + m.authority_id" in query


def test_grants_and_lobbyists_are_disclosures_with_a_country_of_their_own():
    specs = {spec.entity_type: spec for spec in sr.SPECS}
    grants = sr.page_query(specs["eu_cohesion"])
    assert "n.system = 'eu-cohesion'" in grants
    assert "n.detail_country AS country" in grants
    assert "[] AS same_as" in grants
    # The lobbyists' sitemap names them all, linked to anything or not.
    assert specs["eu_lobbying"].every


def test_sitemap_limits_cover_every_ranked_kind():
    # A kind in the SQL without a limit would compare pos to NULL and
    # silently publish nothing of it.
    for kind in ("company", "authority", "eu_cohesion", "contract"):
        assert sitemap_lists.PER_COUNTRY[kind] > 0


class _Session:
    def __init__(self, answer):
        self._answer = answer

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def run(self, query, **params):
        """The canned rows."""
        return self._answer(query, params)


class _Driver:
    def __init__(self, answer):
        self._answer = answer

    def session(self, **_):
        """A session that answers as told."""
        return _Session(self._answer)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def test_the_largest_contracts_are_the_best_of_every_page_of_buyers(monkeypatch):
    monkeypatch.setattr(sitemap_lists, "_BUYERS_PAGE", 1)
    pages = {"a": [{"id": "1", "eur": 5.0}, {"id": "2", "eur": 1.0}],
             "b": [{"id": "3", "eur": 9.0}, {"id": "1", "eur": 5.0}]}

    def answer(query, params):
        if "AWARDED" in query:
            return pages[params["ids"][0]]
        return [{"id": "a"}, {"id": "b"}]
    assert sitemap_lists.largest_contracts(_Driver(answer), "PRT", 2) == ["3", "1"]


def test_grants_are_the_described_ones_largest_first():
    seen = {}

    def answer(query, params):
        seen.update(params, query=query)
        return [{"id": "Q1"}, {"id": "Q2"}]
    assert sitemap_lists.described_grants(_Driver(answer), "CZE", 2) == ["Q1", "Q2"]
    assert seen["code"] == "CZE"
    assert seen["limit"] == 2
    assert seen["min_chars"] == sitemap_lists.MIN_GRANT_DESCRIPTION
    assert "detail_eu_contribution" in seen["query"]
    assert "DESC" in seen["query"]


def test_only_substantial_companies_and_bodies_are_listed():
    """2026-12-24: fontem-web marks a record page under 150 words noindex;
    the lists keep the ones the sample showed to clear it."""
    rebuild = sitemap_lists._REBUILD
    assert "coalesce(f.contracts, 0) >= %(min_contracts)s" in rebuild
    assert "p.importance >= %(min_importance)s" in rebuild
    assert "'eu_cohesion'" not in rebuild  # grants are picked by description
    assert "NOT EXISTS" in sitemap_lists._THIN_LISTED


def test_contract_ids_the_page_route_cannot_address_are_left_out():
    assert "NOT id CONTAINS '/'" in sitemap_lists._LARGEST


class _Conn:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def rollback(self):
        """A failed step's."""


@pytest.fixture
def steps(monkeypatch):
    """The run with every step replaced by one that notes it ran."""
    ran = []
    monkeypatch.setenv("SEARCH_DATABASE_URL", "postgresql://x@localhost/x")
    for name in ("NEO4J_URI", "NEO4J_USER", "NEO4J_PASSWORD"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(sr.GraphDatabase, "driver", lambda *_a, **_k: _Driver(None))
    monkeypatch.setattr(sr.psycopg, "connect", lambda *_a, **_k: _Conn())
    monkeypatch.setattr(sr, "ensure_tables", lambda _conn: ran.append("tables"))
    for name in sr.STEPS:
        monkeypatch.setitem(sr.STEPS, name, lambda *_a, name=name: ran.append(name) or f"{name} ok")
    return ran


def test_the_steps_run_in_the_order_they_read_each_other(steps):
    assert sr.main([]) == 0
    assert steps == ["tables", "ranks", "figures", "countries", "sitemaps"]


def test_one_step_alone(steps):
    assert sr.main(["--only", "sitemaps"]) == 0
    assert steps == ["tables", "sitemaps"]


def _fails(*_):
    raise Neo4jError("transaction timeout")


def test_a_failed_step_fails_the_run_and_the_rest_still_lands(steps, monkeypatch):
    monkeypatch.setitem(sr.STEPS, "figures", _fails)
    assert sr.main([]) == 1
    assert steps == ["tables", "ranks", "countries", "sitemaps"]
    assert "figures FAILED" in sr.LAST_SUMMARY


def test_without_ranks_nothing_else_is_tried(steps, monkeypatch):
    monkeypatch.setitem(sr.STEPS, "ranks", _fails)
    assert sr.main([]) == 1
    assert steps == ["tables"]
