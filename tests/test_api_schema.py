"""The graph schema endpoint: derived, cached, and honest about direction.

The whole point of this endpoint is that a model should never again have to
guess the edge direction or the country-code convention, so those are what
the tests pin: direction is explicit in every relationship row, the
conventions block names ISO-3, and the answer is cached rather than
re-derived per request.
"""
from __future__ import annotations

# pylint: disable=missing-function-docstring,too-few-public-methods

from unittest.mock import MagicMock

from src.api.routers import schema as schema_mod
from tests.dishka_fixtures import make_test_client, cleanup_dishka


class _Result:
    """Iterable of dict rows, with .single() like a neo4j Result."""

    def __init__(self, rows):
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def single(self):
        return self._rows[0] if self._rows else None


_ANSWERS = (
    ("db.labels", [{"label": "Company"}, {"label": "Contract"}]),
    ("db.relationshipTypes", [{"relationshipType": "AWARDED_TO"}]),
    ("count(n)", [{"c": 42}]),
    ("count(r)", [{"c": 188}]),
    ("count(*)", [{"c": 188}]),
    ("keys(n)", [{"k": ["name", "country"]}, {"k": ["name", "gmr_id"]}]),
    ("labels(a) AS f", [{"f": ["Contract"], "t": ["Company"]}]),
)


def _text(query) -> str:
    """The Cypher of a plain string or of a neo4j.Query (which carries a timeout)."""
    return getattr(query, "text", query)


def _handler(query, **_):
    for marker, rows in _ANSWERS:
        if marker in _text(query):
            return _Result(rows)
    return _Result([])


class FakeNeo4jClient:
    def __init__(self, handler=_handler):
        self.calls = 0
        self._handler = handler

    def session(self):
        self.calls += 1
        sess = MagicMock()
        sess.run = self._handler
        sess.__enter__ = lambda s: s
        sess.__exit__ = lambda s, *a: None
        return sess


def _fresh_cache():
    schema_mod._cache["at"] = 0.0  # pylint: disable=protected-access
    schema_mod._cache["payload"] = None  # pylint: disable=protected-access


def test_direction_is_explicit_in_every_relationship():
    # The bug this endpoint answers: a model wrote Company->Contract and got
    # zero rows where Contract-[:AWARDED_TO]->Company holds the data.
    _fresh_cache()
    client = make_test_client(neo4j_client=FakeNeo4jClient())
    resp = client.get("/schema/graph")
    cleanup_dishka()
    assert resp.status_code == 200
    rels = resp.json()["relationships"]
    assert rels == [{
        "pattern": "(Contract)-[:AWARDED_TO]->(Company)",
        "type": "AWARDED_TO", "from": "Contract", "to": "Company",
        "count": 188,
    }]


def test_register_links_carry_what_they_mean():
    # OWNS comes from national registers and AMF's declarations, its owner a
    # company, fund or person (people since 2026-11-25); DIRECTOR_OF is a
    # company's board seat. The note tells a model how to read a stake in
    # either source's spelling (docs/ownership-model.md).
    def handler(query, **_):
        query = _text(query)
        if "db.labels" in query:
            return _Result([{"label": "Company"}])
        if "db.relationshipTypes" in query:
            return _Result([{"relationshipType": "OWNS"}, {"relationshipType": "DIRECTOR_OF"}])
        if "count(n)" in query:
            return _Result([{"c": 10}])
        if "count(r)" in query or "count(*)" in query:
            return _Result([{"c": 5}])
        if "labels(a) AS f" in query:
            return _Result([{"f": ["Company"], "t": ["Company"]}])
        return _Result([])

    _fresh_cache()
    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/schema/graph")
    cleanup_dishka()
    body = resp.json()
    by_type = {r["type"]: r for r in body["relationships"]}
    assert by_type["OWNS"]["pattern"] == "(Company)-[:OWNS]->(Company)"
    assert "person" in by_type["OWNS"]["description"]
    assert "coalesce(r.pct_capital, r.percentage)" in by_type["OWNS"]["description"]
    assert "board" in by_type["DIRECTOR_OF"]["description"]
    assert any("[:OWNS]" in c and "SUBSIDIARY_OF" in c for c in body["conventions"])


def test_an_edge_names_the_specific_label_not_the_shared_base():
    # Taxonomy nodes list a base label first — a Country is
    # ['TaxonomyCode', 'Country'] — and naming the first label told the
    # assistant every trade edge pointed at (TaxonomyCode).
    counts = {"TradeFlow": 15_000_000, "TaxonomyCode": 13_000, "Country": 246}

    def handler(query, **_):  # pylint: disable=too-many-return-statements
        query = _text(query)
        if "db.labels" in query:
            return _Result([{"label": label} for label in sorted(counts)])
        if "db.relationshipTypes" in query:
            return _Result([{"relationshipType": "WITH_PARTNER"}])
        if "count(n)" in query:
            label = query.split("`")[1]
            return _Result([{"c": counts[label]}])
        if "count(r)" in query:
            return _Result([{"c": 15_000_000}])
        if "count(*)" in query:
            return _Result([{"c": 15_000_000 if "TradeFlow" in query else 0}])
        if "labels(a) AS f" in query:
            return _Result([{"f": ["TradeFlow"],
                             "t": ["TaxonomyCode", "Country"]}])
        return _Result([])

    _fresh_cache()
    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/schema/graph")
    cleanup_dishka()
    assert [r["pattern"] for r in resp.json()["relationships"]] == [
        "(TradeFlow)-[:WITH_PARTNER]->(Country)"]


def test_a_label_mostly_shared_with_a_narrower_one_keeps_its_own_pattern():
    # 280k Disclosures are also CohesionProject or Lobbyist; the 2,678
    # Recovery Fund disclosures are only Disclosure. One sample per edge
    # type saw the lobbyists' FILED_BY and never the Disclosure's, so the
    # assistant was not told that (Disclosure)-[:FILED_BY]->(Company).
    counts = {"Company": 3_700_000, "Disclosure": 282_000, "Lobbyist": 17_000}

    def handler(query, **_):  # pylint: disable=too-many-return-statements
        query = _text(query)
        if "db.labels" in query:
            return _Result([{"label": label} for label in sorted(counts)])
        if "db.relationshipTypes" in query:
            return _Result([{"relationshipType": "FILED_BY"}])
        if "count(n)" in query:
            return _Result([{"c": counts[query.split("`")[1]]}])
        if "count(r)" in query:
            return _Result([{"c": 270_000}])
        if "count(*)" in query:
            return _Result([{"c": 0 if "(a:`Company`)" in query else 270_000}])
        if "labels(a) AS f" in query:
            if "size(labels(a)) = 1" in query:
                rows = [] if "(a:`Lobbyist`)" in query else [
                    {"f": ["Disclosure"], "t": ["Company"]}]
            else:
                rows = [{"f": ["Disclosure", "Lobbyist"], "t": ["Company"]}]
            return _Result(rows)
        return _Result([])

    _fresh_cache()
    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/schema/graph")
    cleanup_dishka()
    assert [r["pattern"] for r in resp.json()["relationships"]] == [
        "(Disclosure)-[:FILED_BY]->(Company)",
        "(Lobbyist)-[:FILED_BY]->(Company)",
    ]


def test_a_sample_that_times_out_is_skipped_not_fatal():
    from neo4j.exceptions import ClientError  # pylint: disable=import-outside-toplevel

    def handler(query, **_):
        if "labels(a) AS f" in _text(query) and "(a:`Contract`)" in _text(query) \
                and "size(labels(a))" in _text(query):
            raise ClientError("The transaction has been terminated (timeout)")
        return _handler(query)

    _fresh_cache()
    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/schema/graph")
    cleanup_dishka()
    assert resp.status_code == 200
    assert [r["pattern"] for r in resp.json()["relationships"]] == [
        "(Contract)-[:AWARDED_TO]->(Company)"]


def test_the_conventions_say_where_disclosure_money_lives():
    _fresh_cache()
    client = make_test_client(neo4j_client=FakeNeo4jClient())
    conventions = " ".join(client.get("/schema/graph").json()["conventions"])
    cleanup_dishka()
    assert "detail_amount_eur" in conventions
    assert "'eu-rrf'" in conventions
    assert "(Disclosure)-[:UNDER_PROGRAMME]->(Programme)-[:FINANCED_BY]->(Fund" \
        in conventions.replace('"', "")


def test_conventions_lead_the_payload():
    # Order is prompt design: a 30B that received the conventions at the
    # tail of the JSON ignored them and wrote 'RU'. What must be read
    # first is serialised first.
    _fresh_cache()
    client = make_test_client(neo4j_client=FakeNeo4jClient())
    body = client.get("/schema/graph").text
    cleanup_dishka()
    assert (body.index("conventions") < body.index("relationships")
            < body.index("node_labels"))


def test_labels_carry_counts_and_a_key_union():
    _fresh_cache()
    client = make_test_client(neo4j_client=FakeNeo4jClient())
    resp = client.get("/schema/graph")
    cleanup_dishka()
    nodes = {n["label"]: n for n in resp.json()["node_labels"]}
    assert nodes["Company"]["count"] == 42
    # Union across sampled nodes, sorted — not just the first node's keys.
    assert nodes["Company"]["keys"] == ["country", "gmr_id", "name"]


def test_the_conventions_name_the_country_format():
    _fresh_cache()
    client = make_test_client(neo4j_client=FakeNeo4jClient())
    resp = client.get("/schema/graph")
    cleanup_dishka()
    conventions = " ".join(resp.json()["conventions"])
    assert "ISO-3166 alpha-3" in conventions
    assert "'RUS'" in conventions
    assert "AWARDED_TO" in conventions


def test_the_second_request_is_served_from_cache():
    _fresh_cache()
    fake = FakeNeo4jClient()
    client = make_test_client(neo4j_client=fake)
    first = client.get("/schema/graph")
    sessions_after_first = fake.calls
    second = client.get("/schema/graph")
    cleanup_dishka()
    assert first.status_code == second.status_code == 200
    assert fake.calls == sessions_after_first, \
        "the second request must not touch the graph"


def test_a_stale_cache_beats_a_dead_graph():
    # TTL expired AND the graph refuses: keep serving what we had rather
    # than failing the caller — a stale schema is still a correct schema.
    _fresh_cache()
    good = FakeNeo4jClient()
    client = make_test_client(neo4j_client=good)
    assert client.get("/schema/graph").status_code == 200
    cleanup_dishka()

    schema_mod._cache["at"] = 0.0  # pylint: disable=protected-access

    def _explodes(query, **_):
        raise RuntimeError("graph down")

    client = make_test_client(neo4j_client=FakeNeo4jClient(_explodes))
    resp = client.get("/schema/graph")
    cleanup_dishka()
    assert resp.status_code == 200
    assert resp.json()["relationships"]


def test_no_cache_and_a_dead_graph_is_a_503():
    _fresh_cache()

    def _explodes(query, **_):
        raise RuntimeError("graph down")

    client = make_test_client(neo4j_client=FakeNeo4jClient(_explodes))
    resp = client.get("/schema/graph")
    cleanup_dishka()
    assert resp.status_code == 503


def test_the_endpoint_is_annotated_as_an_agent_tool():
    # The community API derives the get_schema tool from this annotation;
    # losing it silently unplugs the tool.
    _fresh_cache()
    client = make_test_client(neo4j_client=FakeNeo4jClient())
    spec = client.get("/openapi.json").json()
    cleanup_dishka()
    op = spec["paths"]["/schema/graph"]["get"]
    tool = op.get("x-agent-tool")
    assert tool
    assert tool["name"] == "get_schema"
    assert tool["core"] is True


def test_the_data_quality_indexes_are_ensured():
    """Every assertion that seeks on a value, quarantine, bidder-count,
    fund or match property has its index declared and created at start."""
    from src.api import graph_schema  # pylint: disable=import-outside-toplevel
    names = [n for n, _ in graph_schema.DQ_INDEXES]
    assert len(names) == len(set(names))
    for name, target in graph_schema.DQ_INDEXES:
        assert f"CREATE INDEX {name} IF NOT EXISTS FOR {target}" in graph_schema._STATEMENTS  # pylint: disable=protected-access


def test_a_caller_can_ask_for_some_record_types_only():
    """The whole schema runs to 27,000 characters, which a fact check paid for
    on every look-up; one asking for two record types gets those."""
    payload = {
        "conventions": ["Country codes are ISO-3166 alpha-3.",
                        "Contracts point at their winners: (Contract)-[:AWARDED_TO]->(Company).",
                        "A Politician has a group; a ParliamentVote lists its voters."],
        "relationships": [{"pattern": "(Contract)-[:AWARDED_TO]->(Company)", "from": "Contract",
                           "to": "Company"},
                          {"pattern": "(Speech)-[:SPOKEN_BY]->(Politician)", "from": "Speech",
                           "to": "Politician"}],
        "node_labels": [{"label": "Company"}, {"label": "Contract"}, {"label": "Politician"},
                        {"label": "Speech"}, {"label": "ParliamentVote"}],
        "cached_at": 1.0}
    cut = schema_mod.schema_of(payload, {"politician", "Nonsense"})
    assert [n["label"] for n in cut["node_labels"]] == ["Politician"]
    assert [r["pattern"] for r in cut["relationships"]] == ["(Speech)-[:SPOKEN_BY]->(Politician)"]
    assert cut["conventions"] == ["Country codes are ISO-3166 alpha-3.",
                                  "A Politician has a group; a ParliamentVote lists its voters."]
    assert cut["unknown"] == ["Nonsense"]


def test_the_labels_parameter_reaches_the_cut():
    _fresh_cache()
    client = make_test_client(neo4j_client=FakeNeo4jClient())
    whole = client.get("/schema/graph").json()
    some = client.get("/schema/graph", params={"labels": "Company"}).json()
    cleanup_dishka()
    assert {n["label"] for n in whole["node_labels"]} == {"Company", "Contract"}
    assert [n["label"] for n in some["node_labels"]] == ["Company"]
    assert len(some["relationships"]) == 1
