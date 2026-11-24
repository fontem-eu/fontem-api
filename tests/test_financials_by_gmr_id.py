"""A company page asks for financials by gmr_id; the graph answers them.

The routes and GraphDataSource are real; the graph is a fake that, like
Neo4j, matches a gmr_id exactly as stored (lowercase). The routes used to
upper-case every identifier, so a company asked by gmr_id never had
financials: Mota-Engil's showed "no data" with two filed years in the graph.
"""
# pylint: disable=redefined-outer-name,missing-function-docstring
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from src.data.graph.graph_data_source import GraphDataSource
from tests.dishka_fixtures import cleanup_dishka, make_test_client

MOTA = "9d2d9b38-844e-57dc-b350-30241dab71d0"
YEARS = [
    {"f": {"year": 2022, "revenue": 3_806e6, "net_income": 41e6, "total_assets": 8_532e6,
           "total_liabilities": 7_542e6, "equity": 990e6, "source": "ESEF",
           "currency": "EUR"}},
    {"f": {"year": 2021, "revenue": 2_588e6, "net_income": 21e6, "total_assets": 7_391e6,
           "total_liabilities": 6_605e6, "equity": 786e6, "source": "ESEF",
           "currency": "EUR"}},
]


def _graph():
    """Mota-Engil's company node and filed years, found only by its gmr_id
    as stored; every other question finds nothing."""
    def run(cypher, **params):
        result = MagicMock()
        mota = params.get("gid") == MOTA
        result.data.return_value = YEARS if mota and "FinancialYear" in cypher else []
        result.single.return_value = (
            {"gmr_id": MOTA, "name": "MOTA - ENGIL, SGPS S.A.", "ticker": None, "lei": None}
            if mota else None)
        return result
    graph = MagicMock()
    graph.session.return_value.__enter__.return_value.run.side_effect = run
    return graph


@pytest.fixture()
def client(tmp_path):
    graph = _graph()
    yield make_test_client(data_source=GraphDataSource(
        neo4j_client=graph, price_data_dir=str(tmp_path), esef_data_dir=str(tmp_path)),
        neo4j_client=graph)
    cleanup_dishka()


@pytest.mark.parametrize("gmr_id", [MOTA, MOTA.upper()])
def test_a_company_asked_by_gmr_id_has_its_filed_years(client, gmr_id):
    body = client.get(f"/{gmr_id}/fundamentals?years=10").json()
    years = [(row["year"], row["revenue"]) for row in body["per_year"]]
    assert years == [(2022, 3_806e6), (2021, 2_588e6)]
    assert body["gmr_id"] == MOTA
    assert body["company_name"] == "MOTA - ENGIL, SGPS S.A."


@pytest.mark.parametrize("route", ["valuation", "gmr_long"])
def test_the_other_analyses_find_the_company_by_gmr_id_too(client, route):
    assert client.get(f"/{MOTA}/{route}?years=10").status_code == 200


@pytest.mark.parametrize("route", ["fundamentals", "valuation"])
def test_the_amounts_say_which_currency_they_are_in(client, route):
    """The page labelled every company's amounts in dollars, Mota-Engil's
    euros included."""
    body = client.get(f"/{MOTA}/{route}?years=10").json()
    assert body["currency"] == "EUR"
    assert [row["currency"] for row in body["per_year"]] == ["EUR", "EUR"]
