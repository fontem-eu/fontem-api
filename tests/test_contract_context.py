"""A contract page's context: the pair, the supplier, the sector.

The read itself was checked against prod (contract_context's docstring);
these pin what the API makes of its answer, the parameters it binds, how
it resolves an id, and what the endpoint caches.
"""
# `_neo4j` is the attribute the contracts source mounts; swapping its
# session is how every graph-source test pins the wire shape. The router's
# cache is module state, cleared between tests.
# pylint: disable=protected-access
from unittest.mock import MagicMock

import pytest

from src.api.routers import contracts as router_mod
from src.data.graph import contract_context
from src.data.graph._value_quality import canonical_predicate, trusted_value
from src.data.graph.contract_context import CONTEXT_TIMEOUT_S, context_query, shape
from src.data.graph.graph_contract_source import GraphContractSource
from tests.dishka_fixtures import make_test_client, cleanup_dishka


def _row(**overrides):
    """A row as the read returns it, for 024281-2014 as prod answered."""
    row = {
        "ted_notice_id": "024281-2014", "contract_key": "024281-2014",
        "cpv": "09300000", "division": "09",
        "buyer": {"authority_id": "a1", "name": "Mazovian Energy Agency"},
        "supplier_node": {"gmr_id": "g1", "name": "PGE Obrót S.A.", "country": "POL"},
        "pair": {
            "contracts": 2, "value_eur": 1000000.004, "first": "2015-12-26",
            "last": "2020-02-10",
            "items": [{"ted_notice_id": "1-2020", "contract_key": "1-2020",
                       "title": "Electricity", "award_date": "2020-02-10",
                       "value_eur": 600000.0}],
        },
        "supplier": {
            "contracts": 1210, "value_eur": 2.5e8, "buyers": 444,
            "top_buyers": [{"authority_id": "a1", "name": "Mazovian Energy Agency",
                            "contracts": 9, "value_eur": 123.456}],
        },
        "sector": {
            "contracts": 14, "value_eur": 3.0e6, "suppliers": 4,
            "items": [{"ted_notice_id": None, "contract_key": "base-pt:1",
                       "title": "Gas", "award_date": "2019-01-01", "value_eur": None,
                       "supplier": {"gmr_id": "g2", "name": "Gas Co"}}],
        },
    }
    row.update(overrides)
    return row


@pytest.fixture(autouse=True)
def _empty_cache():
    router_mod._CONTEXT_CACHE.clear()
    yield
    router_mod._CONTEXT_CACHE.clear()


def _source(*singles):
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    session.run.side_effect = [MagicMock(**{"single.return_value": s}) for s in singles]
    src._neo4j.session.return_value.__enter__ = MagicMock(return_value=session)
    src._neo4j.session.return_value.__exit__ = MagicMock(return_value=False)
    return src, session


# ── The read ──────────────────────────────────────────────────────────

def test_the_read_binds_its_sizes_and_reads_the_language_it_is_given():
    q = context_query("pl")
    for param in ("$nids", "$pair_items", "$sector_items", "$top_buyers"):
        assert param in q
    assert "title_pl" in q
    assert "name_pl" in q
    assert "title_" not in context_query(None)


def test_the_read_counts_canonical_contracts_and_trusted_values():
    q = context_query(None)
    # The pair, the supplier's totals and the sector each filter to
    # canonical nodes; their values, and the supplier's per buyer, are the
    # values the totals trust.
    assert q.count(f"WHERE {canonical_predicate('o')}") == 1          # the supplier
    assert q.count(f"AND {canonical_predicate('o')}") == 2            # pair, sector
    assert q.count(trusted_value("o")) == 4
    assert "COVERED_BY" in q            # a register twin reads as its pair's page
    assert "o <> ct" in q               # the contract itself is not "another"
    assert "STARTS WITH division" in q  # the sector is the CPV division


def test_the_read_follows_each_identity_class_as_the_entity_pages_do():
    q = context_query(None)
    assert q.count("apoc.path.subgraphNodes") == 2        # the buyer's, the supplier's
    assert "relationshipFilter: 'SAME_AS'" in q           # asserted, never candidates
    assert q.count("WITH DISTINCT o") == 3                # a contract once per section


# ── The shape ─────────────────────────────────────────────────────────

def test_shape_answers_the_sections_the_page_renders():
    out = shape(_row())
    assert out["cpv"] == {"code": "09300000", "division": "09"}
    assert out["buyer"]["authority_id"] == "a1"
    assert out["pair"]["contracts"] == 2
    assert out["pair"]["value_eur"] == 1000000.0
    assert out["pair"]["first"] == "2015-12-26"
    assert out["pair"]["items"][0] == {"ted_notice_id": "1-2020", "contract_key": "1-2020",
                                       "title": "Electricity", "award_date": "2020-02-10",
                                       "value_eur": 600000.0}
    assert "supplier" not in out["pair"]["items"][0]
    assert out["supplier"]["name"] == "PGE Obrót S.A."
    assert out["supplier"]["buyers"] == 444
    assert out["supplier"]["top_buyers"][0]["value_eur"] == 123.46
    assert out["sector"]["suppliers"] == 4
    assert out["sector"]["items"][0]["supplier"] == {"gmr_id": "g2", "name": "Gas Co"}
    assert out["sector"]["items"][0]["value_eur"] is None


def test_a_contract_with_no_named_supplier_has_no_supplier_section():
    out = shape(_row(supplier_node=None,
                     pair={"contracts": 0, "value_eur": 0, "first": None, "last": None,
                           "items": []}))
    assert out["supplier"] is None
    assert out["pair"] == {"contracts": 0, "value_eur": 0.0, "first": None, "last": None,
                           "items": []}


def test_a_contract_with_no_cpv_code_has_no_division():
    out = shape(_row(cpv=None, division="",
                     sector={"contracts": 0, "value_eur": 0, "suppliers": 0, "items": []}))
    assert out["cpv"] == {"code": None, "division": None}
    assert out["sector"]["contracts"] == 0


def test_missing_sections_read_as_empty():
    out = shape(_row(pair=None, supplier=None, sector=None))
    assert (out["pair"]["contracts"], out["pair"]["items"]) == (0, [])
    assert (out["sector"]["contracts"], out["sector"]["items"]) == (0, [])
    assert (out["supplier"]["contracts"], out["supplier"]["top_buyers"]) == (0, [])


# ── The source ────────────────────────────────────────────────────────

def test_the_source_runs_one_bounded_read():
    src, session = _source(_row())
    out = src.get_contract_context("024281-2014", lang="en")
    assert out["supplier"]["buyers"] == 444
    (query,), params = session.run.call_args
    assert query.timeout == CONTEXT_TIMEOUT_S
    assert "title_en" in query.text
    assert params == {"nids": ["024281-2014"], "pair_items": contract_context.PAIR_ITEMS,
                      "sector_items": contract_context.SECTOR_ITEMS,
                      "top_buyers": contract_context.TOP_BUYERS}


def test_a_publication_number_stored_only_as_its_oj_s_reference_is_found():
    src, session = _source(None, _row())
    assert src.get_contract_context("024281-2014") is not None
    assert session.run.call_count == 2
    refs = session.run.call_args.kwargs["nids"]
    assert "2014/S 017-024281" in refs


def test_no_contract_is_none():
    src, session = _source(None)
    assert src.get_contract_context("not-a-number") is None
    assert session.run.call_count == 1  # nothing an OJ S reference could stand for


# ── The endpoint ──────────────────────────────────────────────────────

def _client(answer):
    mock = MagicMock()
    mock.get_contract_context.return_value = answer
    return make_test_client(contract_source=mock), mock


def test_the_endpoint_answers_the_context_in_the_readers_language():
    client, mock = _client(shape(_row()))
    resp = client.get("/contracts/024281-2014/context?lang=pl")
    cleanup_dishka()
    assert resp.status_code == 200
    assert resp.json()["pair"]["contracts"] == 2
    assert resp.headers["cache-control"] == "public, max-age=600"
    mock.get_contract_context.assert_called_once_with("024281-2014", lang="pl")


def test_an_unknown_language_reads_the_originals():
    client, mock = _client(shape(_row()))
    client.get("/contracts/024281-2014/context?lang=xx-evil")
    cleanup_dishka()
    assert mock.get_contract_context.call_args.kwargs["lang"] is None


def test_a_second_ask_is_answered_from_the_cache():
    client, mock = _client(shape(_row()))
    assert client.get("/contracts/024281-2014/context").status_code == 200
    assert client.get("/contracts/024281-2014/context").status_code == 200
    cleanup_dishka()
    assert mock.get_contract_context.call_count == 1


def test_no_contract_is_404_and_is_asked_again_next_time():
    client, mock = _client(None)
    assert client.get("/contracts/nope/context").status_code == 404
    assert client.get("/contracts/nope/context").status_code == 404
    cleanup_dishka()
    assert mock.get_contract_context.call_count == 2
