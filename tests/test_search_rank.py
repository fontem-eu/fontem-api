"""The search rank job's pure parts: the score, the clusters, the queries.

What it does against Postgres (backfill, staging, the apply SQL, the search
queries over the thin table) is covered by tests/test_search_lex_pg.py,
which runs against a real database.
"""
from __future__ import annotations

import math

import pytest

from src.etl import search_rank as sr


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
    q = sr.page_query(sr.NodeSpec("company", "Company", "gmr_id", same_as=True))
    assert "MATCH (n:Company) WHERE n.gmr_id > $after" in q
    assert "ORDER BY n.gmr_id LIMIT $page" in q
    for i, t in enumerate(sr.RANK_TYPES):
        assert f"COUNT {{ (n)-[:{t}]-() }} AS c{i}" in q
    assert "[(n)-[:SAME_AS]-(m) WHERE m:Company" in q
    # Bookkeeping edges never count.
    for t in ("LOCATED_IN", "SAME_AS_CANDIDATE", "NOT_SAME_AS"):
        assert f":{t}]" not in q


def test_page_query_for_a_typed_disclosure_and_no_same_as():
    spec = next(s for s in sr.SPECS if s.entity_type == "eu_lobbying")
    q = sr.page_query(spec)
    assert "WHERE n.system = 'eu-lobbying' AND n.disclosure_id > $after" in q
    assert "[] AS same_as" in q


def test_every_search_type_but_contracts_is_read_from_the_graph():
    # Contracts are ranked by value; everything the sink indexes besides
    # them has a spec, or it would silently never rank.
    assert {s.entity_type for s in sr.SPECS} == {
        "company", "authority", "fund", "eu_cohesion", "eu_lobbying", "sanction", "petition"}


def test_apply_sql_excludes_contracts_from_the_reset_and_ranks_them_by_value():
    stmts = sr._apply_sql()  # pylint: disable=protected-access
    reset = next(s for s in stmts if "lost all its relationships" in s or "SET importance = 0" in s)
    assert "entity_type <> 'contract'" in reset
    by_value = stmts[-1]
    assert "entity_type = 'contract'" in by_value
    assert str(sr.CONTRACT_VALUE_UNIT) in by_value
    # Only rows whose rank moved are written.
    assert all("IS DISTINCT FROM" in s for s in stmts if s.lstrip().startswith("UPDATE")
               and "SET importance = 0" not in s)


def test_main_waits_for_the_backfill_before_ranking(monkeypatch):
    monkeypatch.setenv("SEARCH_DATABASE_URL", "postgresql://x@localhost/x")
    monkeypatch.setattr(sr, "backfill", lambda *a: False)
    monkeypatch.setattr(sr, "prewarm", lambda *a: 0)
    called = []
    monkeypatch.setattr(sr, "ranks", lambda *a: called.append(a) or {})
    assert sr.main([]) == 0
    assert not called
    assert "backfill in progress" in sr.LAST_SUMMARY


def test_main_picks_the_sitemap_lists_after_the_ranks(monkeypatch):
    monkeypatch.setenv("SEARCH_DATABASE_URL", "postgresql://x@localhost/x")
    order = []
    monkeypatch.setattr(sr, "backfill", lambda *a: True)
    monkeypatch.setattr(sr, "prewarm", lambda *a: order.append("prewarm") or 0)
    monkeypatch.setattr(sr, "ranks", lambda *a: order.append("ranks") or {
        "entities_with_links": 1, "clusters": 1, "rows_changed": 1, "duration_s": 1})
    monkeypatch.setattr(sr, "sitemaps", lambda *a: order.append("sitemaps") or {
        "entries": {"company": 2, "contract": 3}, "duration_s": 1})
    assert sr.main([]) == 0
    assert order == ["ranks", "prewarm", "sitemaps"]
    assert "sitemaps: 5 pages" in sr.LAST_SUMMARY


def test_sitemaps_only_leaves_the_ranks_alone(monkeypatch):
    monkeypatch.setenv("SEARCH_DATABASE_URL", "postgresql://x@localhost/x")
    monkeypatch.setattr(sr, "ranks", lambda *a: pytest.fail("ranks ran"))
    monkeypatch.setattr(sr, "backfill", lambda *a: pytest.fail("backfill ran"))
    monkeypatch.setattr(sr, "sitemaps", lambda *a: {"entries": {"company": 2}, "duration_s": 1})
    assert sr.main(["--sitemaps-only"]) == 0
    assert sr.LAST_SUMMARY.startswith("sitemaps:")


def test_sitemap_limits_cover_every_ranked_kind():
    # A kind in the SQL without a limit would compare pos to NULL and
    # silently publish nothing of it.
    from src.data import sitemap_lists  # pylint: disable=import-outside-toplevel
    for kind in ("company", "authority", "eu_cohesion", "contract"):
        assert sitemap_lists.PER_COUNTRY[kind] > 0


def test_sitemap_lists_skip_contract_ids_the_page_route_cannot_address():
    from src.data import sitemap_lists  # pylint: disable=import-outside-toplevel
    assert "strpos(entity_id, '/') = 0" in sitemap_lists._REBUILD  # pylint: disable=protected-access
