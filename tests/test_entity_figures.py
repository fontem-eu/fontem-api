"""The search result cards' figures: the queries that read them from the
graph. What they do against Postgres (the cluster sums, the change-only
writes) is covered by tests/test_entity_ranks_pg.py against a real database.
"""
from __future__ import annotations

from src.data.graph._value_quality import canonical_count, trusted_value_sum
from src.etl import entity_figures as sf


def test_figures_count_what_each_page_totals_in_pages_by_key():
    company, authority = sf.FIGURE_SPECS
    assert (company.entity_type, authority.entity_type) == ("company", "authority")
    q = sf.figures_query(company)
    # A company counts what it won, a public body what it awarded.
    assert "(n)<-[:AWARDED_TO]-(ct:Contract)" in q
    assert "(n)-[:AWARDED]->(ct:Contract)" in sf.figures_query(authority)
    # The page's own rules: each contract once, canonical nodes, trusted values.
    assert "WITH DISTINCT ct" in q
    assert canonical_count("ct") in q
    assert trusted_value_sum("ct") in q
    assert "n.gmr_id > $after" in q
    assert "ORDER BY n.gmr_id LIMIT $page" in q


def test_a_shared_cluster_is_counted_over_all_its_records_at_once():
    q = sf.cluster_figures_query(sf.FIGURE_SPECS[0])
    # Every record of each cluster, then each contract once across them.
    assert q.startswith("UNWIND $clusters AS cl")
    assert "UNWIND cl.ids AS id" in q
    assert "MATCH (n:Company {gmr_id: id})" in q
    assert q.index("UNWIND cl.ids") < q.index("WITH DISTINCT ct") < q.index(canonical_count("ct"))
    assert "RETURN cl.k AS k, contracts, value_eur" in q
