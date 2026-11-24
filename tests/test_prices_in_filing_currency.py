"""Price ratios by gmr_id, with prices in the currency the filing is in.

A company page asks by gmr_id. The price layer looked for a price file
named after the id, so no company reached from search had a P/E. And a
price is in its listing's currency (London: pence) while the figures are
in the filing's: a London price in pence against dollar earnings made a
P/E a hundred times too high.

The routes, GraphDataSource, the price files and the index are real; the
graph and the currency service are fakes.
"""
# pylint: disable=redefined-outer-name,missing-function-docstring
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pandas as pd
import pytest

from src.data.graph.graph_data_source import GraphDataSource
from src.services.currency.client import RateSeries
from tests.dishka_fixtures import cleanup_dishka, make_test_client

MOTA = "9d2d9b38-844e-57dc-b350-30241dab71d0"
SHELL = "1b0f0c55-7e3b-5a8e-9a3d-3f8c2b7d4e01"
NOPRICE = "5c1e9d7a-0b4f-5d2e-8c3a-6f7e8d9c0b12"
COMPANIES = {
    MOTA: ("MOTA - ENGIL, SGPS S.A.", "EGL.LS", [
        {"year": 2022, "net_income": 30e6, "eps": 0.10, "currency": "EUR", "source": "esef"},
        {"year": 2021, "net_income": 15e6, "eps": 0.05, "currency": "EUR", "source": "esef"},
    ]),
    SHELL: ("SHELL PLC", "SHEL.L", [
        {"year": 2024, "net_income": 15e9, "eps": 2.50, "currency": "USD", "source": "esef",
         "long_term_debt": 40e9, "cash_and_equivalents": 30e9},
    ]),
    NOPRICE: ("NO CURRENCY SA", "NOC.PA", [
        {"year": 2024, "net_income": 1e6, "eps": 0.50, "currency": "EUR", "source": "esef"},
    ]),
}
# Units per EUR; GBp is GBP's pence (scale 0.01), as the currency service says.
RATES = {"GBp": ("GBP", 0.01, 0.85), "GBP": ("GBP", 1.0, 0.85), "USD": ("USD", 1.0, 1.10),
         "EUR": ("EUR", 1.0, 1.0)}


def _graph():
    def run(cypher, **params):
        result = MagicMock()
        company = COMPANIES.get(params.get("gid"))
        years = company[2] if company else []
        result.data.return_value = (
            [{"f": f} for f in years][:params.get("years", 10)]
            if "FinancialYear" in cypher else [])
        result.single.return_value = (
            {"gmr_id": params["gid"], "name": company[0], "ticker": None, "lei": None}
            if company else None)
        return result
    graph = MagicMock()
    graph.session.return_value.__enter__.return_value.run.side_effect = run
    return graph


class _Rates:
    """The currency service's /v1/rates, at a constant rate."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def rates(self, currency, start, end):
        self.asked.append(currency)
        if currency not in RATES:
            return None
        iso, scale, rate = RATES[currency]
        return RateSeries(iso, scale, pd.Series(rate, index=pd.date_range(start, end)))


def _prices(tmp_path):
    daily = tmp_path / "daily"
    daily.mkdir()
    closes = {
        "EGL.LS": [("2021-06-01", 1.10), ("2021-06-02", 1.30),
                   ("2022-06-01", 1.40), ("2022-06-02", 1.60)],
        "SHEL.L": [("2024-06-03", 2500.0), ("2024-06-04", 2500.0)],
        "NOC.PA": [("2024-06-03", 10.0)],
    }
    for symbol, rows in closes.items():
        (daily / f"{symbol}.csv").write_text(
            "Date,Open,High,Low,Close,Volume\n"
            + "".join(f"{d},{c},{c},{c},{c},1000\n" for d, c in rows))
    (tmp_path / "universe_graph.json").write_text(json.dumps(
        {gid: {"ticker": symbol} for gid, (_n, symbol, _y) in COMPANIES.items()}))
    # The fetcher's index: NOC.PA's currency not recorded yet.
    (tmp_path / "_index.yml").write_text(
        "EGL.LS:\n  currency: EUR\nSHEL.L:\n  currency: GBp\nNOC.PA:\n  rows: '1'\n")
    return tmp_path


@pytest.fixture()
def rates():
    return _Rates()


@pytest.fixture()
def client(tmp_path, rates):
    graph = _graph()
    yield make_test_client(data_source=GraphDataSource(
        neo4j_client=graph, price_data_dir=str(_prices(tmp_path)),
        esef_data_dir=str(tmp_path), currency_client=rates), neo4j_client=graph)
    cleanup_dishka()


def _pe(client, gmr_id):
    body = client.get(f"/{gmr_id}/fundamentals?years=10").json()
    return {row["year"]: row.get("pe") for row in body["per_year"]}, body


def test_a_company_asked_by_gmr_id_has_a_pe_from_its_home_listing(client, rates):
    """Mota-Engil: EUR prices, EUR filing, EPS filed but no share count."""
    pe, body = _pe(client, MOTA)
    assert pe[2022] == pytest.approx(1.50 / 0.10)
    assert pe[2021] == pytest.approx(1.20 / 0.05)
    assert body["market_snapshot"]["currency"] == "EUR"
    assert not rates.asked  # same currency: nothing to convert


def test_a_price_in_pence_meets_dollar_earnings_in_dollars(client):
    """2,500p = GBP 25 = USD 25 x 1.10/0.85 ≈ 32.35; EPS USD 2.50."""
    pe, body = _pe(client, SHELL)
    assert pe[2024] == pytest.approx(2500 * 0.01 * 1.10 / 0.85 / 2.50)
    assert body["currency"] == "USD"
    assert body["market_snapshot"]["currency"] == "GBp"


def test_no_ratio_when_the_listing_currency_is_not_known(client):
    pe, _ = _pe(client, NOPRICE)
    assert pe[2024] is None


def test_the_market_cap_is_in_the_filings_currency(client):
    """Last close in USD x the shares the EPS implies (15e9 / 2.50)."""
    body = client.get(f"/{SHELL}/valuation?years=10").json()
    expected = 2500 * 0.01 * 1.10 / 0.85 * (15e9 / 2.50)
    assert body["valuation_snapshot"]["market_cap"] == pytest.approx(expected)
    assert body["currency"] == "USD"


BEAZLEY = "0109ab41-50cd-5e2b-9494-c913f85f974c"


def test_a_year_whose_eps_is_in_another_scale_gets_no_per_share_ratio(tmp_path, rates):
    """Beazley's 2025 report gives EPS 149.4 'USD' (cents; 2023: 1.547,
    2024: 1.751). That year implies 1/100 of the shares: no P/E for it and
    no market cap from it; the other years keep theirs."""
    COMPANIES[BEAZLEY] = ("BEAZLEY PLC", "BEZ.L", [
        {"year": 2025, "net_income": 950e6, "eps": 149.4, "currency": "USD", "source": "esef"},
        {"year": 2024, "net_income": 1080e6, "eps": 1.751, "currency": "USD", "source": "esef"},
        {"year": 2023, "net_income": 1010e6, "eps": 1.547, "currency": "USD", "source": "esef"},
    ])
    try:
        prices = _prices(tmp_path)
        (prices / "daily" / "BEZ.L.csv").write_text(
            "Date,Open,High,Low,Close,Volume\n"
            "2024-06-03,800,800,800,800,1\n2025-06-03,900,900,900,900,1\n")
        (prices / "_index.yml").write_text(
            (prices / "_index.yml").read_text() + "BEZ.L:\n  currency: GBp\n")
        graph = _graph()
        client = make_test_client(data_source=GraphDataSource(
            neo4j_client=graph, price_data_dir=str(prices),
            esef_data_dir=str(tmp_path), currency_client=rates), neo4j_client=graph)
        try:
            pe, body = _pe(client, BEAZLEY)
            assert pe[2025] is None
            assert pe[2024] == pytest.approx(800 * 0.01 * 1.10 / 0.85 / 1.751)
            assert "market_cap" not in body["market_snapshot"]
        finally:
            cleanup_dishka()
    finally:
        del COMPANIES[BEAZLEY]
def test_the_enterprise_value_adds_the_filings_net_debt(client):
    """Market cap + long-term debt - cash, all in USD."""
    body = client.get(f"/{SHELL}/valuation?years=10").json()
    market_cap = 2500 * 0.01 * 1.10 / 0.85 * (15e9 / 2.50)
    assert body["valuation_snapshot"]["enterprise_value"] == pytest.approx(market_cap + 10e9)
    assert body["per_year"][0]["net_debt"] == pytest.approx(10e9)


def test_no_enterprise_value_when_the_debt_is_not_known(client):
    """Mota-Engil's filings tag no long-term debt: its EV is not its market
    cap, and its net debt is not minus its cash."""
    body = client.get(f"/{MOTA}/valuation?years=10").json()
    assert body["valuation_snapshot"]["market_cap"] > 0
    assert "enterprise_value" not in body["valuation_snapshot"]
    assert all("net_debt" not in row for row in body["per_year"])
