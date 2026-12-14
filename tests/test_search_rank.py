"""The search rank job's pure parts: the score, the clusters, the queries.

What it does against Postgres (backfill, staging, the apply SQL, the search
queries over the thin table) is covered by tests/test_search_lex_pg.py,
which runs against a real database.
"""
from __future__ import annotations

import math

import psycopg
import pytest

from neo4j.exceptions import Neo4jError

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
    assert "[(n)-[:SAME_AS]-(m) WHERE m:Company OR m:Authority" in q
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
        "company", "authority", "fund", "eu_cohesion", "eu_lobbying", "sanction", "petition",
        "legislation", "wikidata", "person", "politician"}


def test_people_rank_by_the_companies_they_own_and_direct():
    """Register people (Zucman Z2) are searchable: ranked like the others,
    by their links, and the register links lift companies too."""
    person = next(s for s in sr.SPECS if s.entity_type == "person")
    assert (person.label, person.key) == ("Person", "gmr_id")
    assert {"OWNS", "DIRECTS", "DIRECTOR_OF"} <= set(sr.RANK_TYPES)


def test_a_petitions_supporters_and_an_acts_weight_count_like_a_relationship():
    petition = sr.page_query(next(s for s in sr.SPECS if s.entity_type == "petition"))
    assert "toInteger(n.total_supporters), 0) / 10000" in petition and " AS cx" in petition
    act = sr.page_query(next(s for s in sr.SPECS if s.entity_type == "legislation"))
    assert "n.celex CONTAINS '('" in act and "MATCH (n:LegalAct) WHERE n.celex > $after" in act
    # ln(1 + supporters / 10k): a million signatures about a connected company's breadth.
    assert round(sr.importance([100]), 1) == 4.6


def test_companies_carry_their_nuts_3_region_and_others_none():
    company = sr.page_query(next(s for s in sr.SPECS if s.entity_type == "company"))
    assert "(n)-[:LOCATED_IN]->(r:NUTSRegion) WHERE r.level = 3 | r.code][0] AS nuts" in company
    authority = sr.page_query(next(s for s in sr.SPECS if s.entity_type == "authority"))
    assert "null AS nuts" in authority
    change = next(s for s in sr._score_sql() if "rank_nuts" in s)  # pylint: disable=protected-access
    assert "coalesce(r.nuts, l.nuts)" in change
    assert "nuts = coalesce(c.nuts, l.nuts)" in sr._APPLY_CHUNK_SQL  # pylint: disable=protected-access


def test_a_wikidata_item_joins_the_one_entity_it_describes():
    uf = sr.UnionFind()
    uf.union("company:b", "company:c")  # one company, two SAME_AS records
    joined = sr.join_wikidata(uf, {
        "wikidata:Q1": ["company:a"],
        "wikidata:Q2": ["company:b", "company:c"],
        "wikidata:Q3": ["company:d", "company:e"],  # a group and a subsidiary: not one
        "wikidata:Q4": [],
    })
    assert joined == 2
    assert uf.find("wikidata:Q1") == uf.find("company:a") == "company:a"
    assert uf.find("wikidata:Q2") == uf.find("company:b")
    assert uf.find("company:d") != uf.find("company:e")
    assert uf.find("wikidata:Q3") == "wikidata:Q3"


def test_the_changes_are_worked_out_without_a_lock():
    stmts = sr._score_sql()  # pylint: disable=protected-access
    assert not [s for s in stmts if "UPDATE" in s]
    change = next(s for s in stmts if "rank_change AS" in s)
    assert "l.entity_type = 'contract' THEN v.by_value" in change
    assert str(sr.CONTRACT_VALUE_UNIT) in change
    assert "IS DISTINCT FROM" in change  # only rows whose rank moved are written


class _Conn:
    """A connection with ``total`` changes to write, on which other writers
    hold the rows ``held`` lists, one set per pass over them."""

    def __init__(self, total, held):
        self.total, self.held = total, [set(h) for h in held]
        self.passes = []
        self.rows = []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return None

    def execute(self, stmt, params=None):
        if stmt == sr._APPLY_CHUNK_SQL:  # pylint: disable=protected-access
            held = self.held[0] if self.held else set()
            self.rows = [(n,) for n in params["ns"] if n not in held]
            self.passes.append(list(params["ns"]))

    def fetchone(self):
        return (self.total,)

    def fetchall(self):
        return self.rows

    def commit(self):
        self.passes.append("commit")


def _apply(monkeypatch, conn):
    waits = []

    def wait(seconds):
        waits.append(seconds)
        conn.held.pop(0)
    monkeypatch.setattr(sr.time, "sleep", wait)
    monkeypatch.setattr(sr, "_APPLY_CHUNK", 3)
    return sr._apply(conn), waits  # pylint: disable=protected-access


def test_rows_another_writer_holds_are_written_at_the_end(monkeypatch):
    conn = _Conn(total=5, held=[{2, 5}, {5}, set()])
    changed, waits = _apply(monkeypatch, conn)
    assert changed == 5 and len(waits) == 2
    assert [p for p in conn.passes if p != "commit"] == [[1, 2, 3], [4, 5], [2, 5], [5]]
    assert conn.passes.count("commit") == 5  # the scoring, then each range


def test_rows_never_let_go_are_left_for_the_next_run(monkeypatch, caplog):
    conn = _Conn(total=3, held=[{2}] * 20)
    changed, waits = _apply(monkeypatch, conn)
    assert changed == 2
    assert len(waits) == sr._HELD_TRIES  # pylint: disable=protected-access
    assert "1 of 3 rows left for the next run" in caplog.text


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
    monkeypatch.setattr(sr, "ensure_type_indexes", lambda *a: order.append("type_indexes") or {
        "built": [{"type": "legislation", "seconds": 1}], "waiting": []})
    monkeypatch.setattr(sr, "figures", lambda *a: order.append("figures") or {
        "entities": 7, "rows_changed": 2, "duration_s": 1})
    monkeypatch.setattr(sr, "countries", lambda *a: order.append("countries") or {
        "contracts": {"FRA": 3, "PRT": 2}, "duration_s": 1})
    assert sr.main([]) == 0
    # The figures sum over the clusters the ranks wrote; the index builds
    # read the whole big table: before the prewarm.
    assert order == ["ranks", "figures", "countries", "type_indexes", "prewarm", "sitemaps"]
    assert "figures: 7 entities, 2 rows changed" in sr.LAST_SUMMARY
    assert "countries: 2 profiles, 5 contracts" in sr.LAST_SUMMARY
    assert "sitemaps: 5 pages" in sr.LAST_SUMMARY
    assert "type indexes: built 1, waiting 0" in sr.LAST_SUMMARY


def test_a_failed_index_build_fails_the_run_after_the_prewarm_and_sitemaps(monkeypatch):
    monkeypatch.setenv("SEARCH_DATABASE_URL", "postgresql://x@localhost/x")
    order = []
    monkeypatch.setattr(sr, "backfill", lambda *a: True)
    monkeypatch.setattr(sr, "prewarm", lambda *a: order.append("prewarm") or 0)
    monkeypatch.setattr(sr, "ranks", lambda *a: {
        "entities_with_links": 1, "clusters": 1, "rows_changed": 1, "duration_s": 1})
    monkeypatch.setattr(sr, "sitemaps", lambda *a: order.append("sitemaps") or {
        "entries": {"company": 2}, "duration_s": 1})

    def broken(*_):
        raise psycopg.OperationalError("canceling statement due to lock timeout")
    monkeypatch.setattr(sr, "ensure_type_indexes", broken)
    monkeypatch.setattr(sr, "figures", lambda *a: None)
    monkeypatch.setattr(sr, "countries", lambda *a: {"contracts": {}, "duration_s": 1})
    assert sr.main([]) == 1
    assert order == ["prewarm", "sitemaps"]
    assert "type indexes FAILED: canceling statement" in sr.LAST_SUMMARY


def test_type_indexes_only_builds_and_nothing_else(monkeypatch):
    monkeypatch.setenv("SEARCH_DATABASE_URL", "postgresql://x@localhost/x")
    monkeypatch.setattr(sr, "backfill", lambda *a: pytest.fail("backfill ran"))
    monkeypatch.setattr(sr, "ranks", lambda *a: pytest.fail("ranks ran"))
    monkeypatch.setattr(sr, "ensure_type_indexes",
                        lambda *a: {"built": [], "waiting": ["wikidata"]})
    assert sr.main(["--type-indexes-only"]) == 0
    assert sr.LAST_SUMMARY == "type indexes: built 0, waiting 1"


def test_small_types_are_the_ones_under_the_share():
    class Conn:
        def execute(self, _sql):
            class R:
                def fetchall(self):
                    return [("company", 880), ("contract", 60), ("legislation", 40),
                            ("sanction", 19), ("Bad Name", 1)]
            return R()
    assert sr.small_types(Conn()) == ["contract", "legislation", "sanction"]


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


def test_a_failed_figures_step_fails_the_run_and_the_rest_still_lands(monkeypatch):
    monkeypatch.setenv("SEARCH_DATABASE_URL", "postgresql://x@localhost/x")
    order = []
    monkeypatch.setattr(sr, "backfill", lambda *a: True)
    monkeypatch.setattr(sr, "prewarm", lambda *a: order.append("prewarm") or 0)
    monkeypatch.setattr(sr, "ranks", lambda *a: {
        "entities_with_links": 1, "clusters": 1, "rows_changed": 1, "duration_s": 1})
    monkeypatch.setattr(sr, "ensure_type_indexes", lambda *a: {"built": [], "waiting": []})
    monkeypatch.setattr(sr, "sitemaps", lambda *a: order.append("sitemaps") or {
        "entries": {"company": 2}, "duration_s": 1})

    def broken(*_):
        raise Neo4jError("transaction timeout")
    monkeypatch.setattr(sr, "figures", broken)
    monkeypatch.setattr(sr, "countries", broken)
    assert sr.main([]) == 1
    assert order == ["prewarm", "sitemaps"]
    assert "figures FAILED" in sr.LAST_SUMMARY
    assert "countries FAILED" in sr.LAST_SUMMARY


def test_figures_only_counts_and_nothing_else(monkeypatch):
    monkeypatch.setenv("SEARCH_DATABASE_URL", "postgresql://x@localhost/x")
    monkeypatch.setattr(sr, "backfill", lambda *a: pytest.fail("backfill ran"))
    monkeypatch.setattr(sr, "ranks", lambda *a: pytest.fail("ranks ran"))
    pages = []
    monkeypatch.setattr(sr, "figures", lambda dsn, page: pages.append(page) or None)
    assert sr.main(["--figures-only", "--figures-page", "1000"]) == 0
    assert pages == [1000]
    # Before the search-migrate hook made the table: skipped, said so.
    assert sr.LAST_SUMMARY == "figures: skipped (no search.entity_figures yet)"
