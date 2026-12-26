"""An authority that is also a company shows what it did as a company.

The company page of a :Company with an :Authority twin redirects to the
authority's page (fontem-web#836), which read only the buying side: a
body that mostly sells -- Swietelsky Rail CZ won 42 contracts and bought
2 -- showed its purchases and hid its wins. The authority profile now
carries ``as_company``: the class's company records, the contracts they
won (each once), Recovery Fund receipts, listings, owners and holdings.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from src.data.graph import authority_ensemble
from src.data.graph.authority_ensemble import company_side
from tests.dishka_fixtures import cleanup_dishka, make_test_client

SWIETELSKY = [
    {"gmr_id": "c-main", "name": "SWIETELSKY Rail CZ s.r.o.", "country": "CZE"},
    {"gmr_id": "c-typo", "name": "Swieteslky Rail CZ s.r.o.", "country": "CZE"},
]


class _Result:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def single(self):
        return self._rows[0] if self._rows else None

    def data(self):
        return list(self._rows)


class _Graph:
    """Answers each query by a fragment of its text; records what was asked."""

    def __init__(self, answers=None):
        self.answers, self.asked = answers or {}, []

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def run(self, query, **kwargs):
        self.asked.append((query, kwargs))
        for fragment, rows in self.answers.items():
            if fragment in query:
                return _Result(rows)
        return _Result()


def _twin_graph(**over):
    answers = {
        "WITH me WHERE me:Company": SWIETELSKY,
        "MATCH (ct:Contract)-[:AWARDED_TO]->(c)": [{"total": 653810113.17, "cnt": 17}],
        "system: 'eu-rrf'": [
            {"disclosure_id": "CZE:1", "eur": 2.0e6, "country": "CZE",
             "snapshot_date": "2026-11-22", "measures": ["Rail"]},
            {"disclosure_id": "CZE:2", "eur": 0.5e6, "country": "CZE",
             "snapshot_date": "2026-11-22", "measures": []},
        ],
        "LISTED_AS": [{"ticker": "SWR.PR", "exchange": "PR", "currency": "CZK", "active": True}],
        "CALL (c)": [
            {"side": "owner", "count": 1, "items": [
                {"gmr_id": "o-1", "name": "Swietelsky AG", "country": "AUT",
                 "relations": ["direct", "shares"]}]},
        ],
    }
    answers.update(over)
    return _Graph(answers)


def test_an_authority_without_a_company_twin_costs_one_query():
    graph = _Graph()
    assert company_side(graph, "a-1") is None
    assert len(graph.asked) == 1
    query, kwargs = graph.asked[0]
    assert "MATCH (_seed:Authority {authority_id: $aid})" in query
    assert "relationshipFilter: 'SAME_AS'" in query
    assert kwargs == {"aid": "a-1"}


def test_the_twins_are_found_across_the_identity_class_most_wins_first():
    query = authority_ensemble._MEMBERS  # pylint: disable=protected-access
    assert "apoc.path.subgraphNodes" in query
    assert "me:Company" in query
    assert "ORDER BY COUNT { (me)<-[:AWARDED_TO]-() } DESC" in query


def test_wins_count_each_contract_once_across_the_twins():
    # A contract awarded to both records of one body is one contract: the
    # rows are made distinct before the canonical count and value sum.
    query = authority_ensemble._WON  # pylint: disable=protected-access
    distinct, aggregate = query.index("WITH DISTINCT ct"), query.index("sum(CASE")
    assert distinct < aggregate
    assert "ct.is_current = true" in query
    assert "value_low_confidence" in query


def test_the_company_side_reads_every_twin():
    graph = _twin_graph()
    out = company_side(graph, "a-1")
    assert out["gmr_id"] == "c-main"
    assert [c["gmr_id"] for c in out["companies"]] == ["c-main", "c-typo"]
    assert out["contract_count"] == 17
    assert out["total_contract_value_eur"] == 653810113.17
    for query, kwargs in graph.asked[1:]:
        assert kwargs["gids"] == ["c-main", "c-typo"], query


def test_recovery_fund_rows_add_up():
    rrf = company_side(_twin_graph(), "a-1")["recovery_fund"]
    assert rrf["total_eur"] == 2.5e6
    assert rrf["snapshot_date"] == "2026-11-22"
    assert [d["disclosure_id"] for d in rrf["disclosures"]] == ["CZE:1", "CZE:2"]


def test_listings_and_ownership_come_through():
    out = company_side(_twin_graph(), "a-1")
    assert out["listings"][0]["ticker"] == "SWR.PR"
    assert out["owners"]["count"] == 1
    assert out["owners"]["items"][0]["relations"] == ["direct", "shares"]
    assert out["holdings"] == {"count": 0, "items": []}


def test_ownership_leaves_out_the_class_itself_and_is_capped():
    query = authority_ensemble._OWNERSHIP  # pylint: disable=protected-access
    assert "WHERE NOT o.gmr_id IN $gids" in query
    assert ":OWNS" in query
    assert ":SUBSIDIARY_OF" in query
    assert "[..$limit]" in query


def test_a_twin_with_nothing_else_has_empty_sections():
    graph = _twin_graph(**{"MATCH (ct:Contract)-[:AWARDED_TO]->(c)": [],
                           "system: 'eu-rrf'": [], "LISTED_AS": [], "CALL (c)": []})
    out = company_side(graph, "a-1")
    assert out["contract_count"] == 0
    assert out["total_contract_value_eur"] == 0
    assert out["recovery_fund"] is None
    assert out["listings"] == []
    assert out["owners"] == {"count": 0, "items": []}


# ── on the authority profile ─────────────────────────────────────────


class _Contracts:
    @staticmethod
    def get_authority_contracts(authority_id, **_):
        return {"authority_name": "SWIETELSKY Rail CZ s.r.o.", "country": "CZE",
                "contract_count": 1, "total_spend_eur": 1.0, "contracts": [],
                "authority_id": authority_id}


def _profile(graph):
    client = make_test_client(contract_source=_Contracts(), neo4j_client=graph)
    try:
        response = client.get("/authorities/a-1")
        assert response.status_code == 200, response.text
        return response.json()
    finally:
        cleanup_dishka()


def test_the_authority_profile_carries_its_company_side():
    body = _profile(_twin_graph())
    assert body["contract_count"] == 1
    assert body["as_company"]["contract_count"] == 17
    assert body["as_company"]["gmr_id"] == "c-main"


def test_an_ordinary_authority_has_no_company_side():
    assert _profile(_Graph())["as_company"] is None


def test_the_wikidata_item_may_come_from_the_company_record():
    graph = _twin_graph()
    real_run = graph.run

    def run(query, **kwargs):
        if "HAS_WIKI" in query:
            graph.asked.append((query, kwargs))
            on_company = "(e:Company " in query
            return _Result([{"qid": "Q1"}] if on_company else [])
        return real_run(query, **kwargs)

    graph.run = run
    body = _profile(graph)
    assert body["wikidata_qid"] == "Q1"
    asked = [kw for q, kw in graph.asked if "(e:Company " in q]
    assert asked == [{"id": "c-main"}]


# ── cohesion grants, read across the class ──────────────────────────


def test_cohesion_grants_are_read_across_the_identity_class():
    from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
        GraphContractSource)
    graph = _Graph({"RETURN c.name AS name": [{"name": "Région Bretagne", "country": "FRA"}],
                    "count(d) AS grant_count": [{"grant_count": 2, "total_eu": 3.0}]})
    out = GraphContractSource(graph).get_company_cohesion_grants("c-1")
    assert out["grant_count"] == 2
    assert out["total_eu_contribution"] == 3.0
    reads = [(q, kw) for q, kw in graph.asked if "eu-cohesion" in q]
    assert len(reads) == 2
    for query, kwargs in reads:
        assert "apoc.path.subgraphNodes" in query
        # Distinct before the list and the sum: a grant filed by two
        # records of one body is one grant.
        assert query.index("WITH DISTINCT d") < query.index("RETURN")
        # An unnamed collapse node is never pulled in through the class.
        assert "nan" in kwargs["unnamed"]
        assert kwargs["gid"] == "c-1"
