"""A company page asks for its prices by gmr_id; the price files are named
by Yahoo symbol.

Search results and the sitemap link to /company/<gmr_id>, and the page's
price panel asked /api/<gmr_id>/prices: a file that never exists, so no
company reached from search showed a price (2026-11-22). Here the route,
GraphDataSource, the two symbol lists and the price files are all real; only
the graph's answer (a company's LEI and name) is stubbed.
"""
from __future__ import annotations
# pylint: disable=redefined-outer-name

import json
from datetime import date, timedelta
from unittest.mock import MagicMock

import pytest

from src.data.graph.graph_data_source import GraphDataSource
from tests.dishka_fixtures import cleanup_dishka, make_test_client

GALP_ID = "0b1f6e43-3f5c-5a1e-9d9a-2c8f3c6b1a77"
MOTA_ID = "9d2d9b38-844e-57dc-b350-30241dab71d0"
MOTA_LEI = "549300L6RR1203WN9F57"
UNLISTED_ID = "11111111-2222-5333-8444-555555555555"

COMPANIES = {
    GALP_ID: {"lei": "549300BRQ5FK4N6Q2D27", "name": "GALP ENERGIA, SGPS, S.A."},
    MOTA_ID: {"lei": MOTA_LEI, "name": "MOTA - ENGIL, SGPS S.A."},
    UNLISTED_ID: {"lei": None, "name": "A private company"},
}


def _graph():
    """A Neo4j client answering the company lookup by gmr_id."""
    def run(_cypher, **params):
        result = MagicMock()
        result.single.return_value = COMPANIES.get(params.get("gid"))
        result.data.return_value = []
        return result
    session = MagicMock()
    session.run.side_effect = run
    neo4j = MagicMock()
    neo4j.session.return_value.__enter__.return_value = session
    neo4j.session.return_value.__exit__.return_value = False
    return neo4j


def _prices(path, close):
    days = [date.today() - timedelta(days=d) for d in range(10, 0, -1)]
    path.write_text("Date,Open,High,Low,Close,Volume\n" + "".join(
        f"{d},{close},{close},{close},{close},1000\n" for d in days), encoding="utf-8")


@pytest.fixture
def client(tmp_path):
    prices = tmp_path / "prices"
    (prices / "daily").mkdir(parents=True)
    _prices(prices / "daily" / "GALP.LS.csv", 17.5)
    _prices(prices / "daily" / "EGL.LS.csv", 4.8)
    _prices(prices / "daily" / "GAL.F.csv", 17.4)
    (prices / "universe_graph.json").write_text(json.dumps(
        {GALP_ID: {"ticker": "GALP.LS", "name": "GALP ENERGIA, SGPS, S.A.", "listings": [
            {"symbol": "GAL.F", "mic": "XFRA", "venue": "DEUTSCHE BOERSE AG",
             "country": "DEU", "currency": "EUR", "regulated": True, "home": False},
            {"symbol": "GALP.LS", "mic": "XLIS", "venue": "EURONEXT - EURONEXT LISBON",
             "country": "PRT", "currency": "EUR", "regulated": True, "home": True},
            {"symbol": "GALP.MC", "mic": "XMAD", "venue": "BOLSA DE MADRID",
             "country": "ESP", "currency": "EUR", "regulated": True, "home": False},
        ]}}), encoding="utf-8")
    esef = tmp_path / "esef"
    esef.mkdir()
    (esef / "eu_entities.json").write_text(json.dumps({
        "EGL": {"lei": MOTA_LEI, "ticker": "EGL", "exchange": "PL", "yahoo_symbol": "EGL.LS"},
    }), encoding="utf-8")
    source = GraphDataSource(neo4j_client=_graph(), price_data_dir=str(prices),
                             esef_data_dir=str(esef))
    yield make_test_client(data_source=source)
    cleanup_dishka()


def test_a_company_in_the_price_universe_is_found_by_gmr_id(client):
    resp = client.get(f"/{GALP_ID}/prices?period=1m")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ticker"] == "GALP.LS"
    assert body["name"] == "GALP ENERGIA, SGPS, S.A."
    assert body["bars"][-1]["close"] == 17.5


def test_an_esef_filer_is_found_through_its_lei(client):
    """Mota-Engil is not in the price universe (the graph lost its Lisbon
    listing); the ESEF filer list knows its Yahoo symbol."""
    body = client.get(f"/{MOTA_ID}/prices?period=1m").json()
    assert body["ticker"] == "EGL.LS"
    assert body["bars"][-1]["close"] == 4.8


def test_a_company_without_a_listed_symbol_is_a_404(client):
    resp = client.get(f"/{UNLISTED_ID}/prices")
    assert resp.status_code == 404
    assert "No listed symbol" in resp.json()["detail"]


def test_a_ticker_is_still_read_as_a_ticker(client):
    assert client.get("/GALP.LS/prices?period=1m").json()["ticker"] == "GALP.LS"


def test_a_company_lists_its_venues_home_first_with_their_last_close(client):
    body = client.get(f"/{GALP_ID}/listings").json()
    assert body["name"] == "GALP ENERGIA, SGPS, S.A."
    quotes = body["listings"]
    assert [q["symbol"] for q in quotes] == ["GALP.LS", "GAL.F", "GALP.MC"]
    assert quotes[0]["home"] is True
    assert quotes[0]["venue"] == "EURONEXT - EURONEXT LISBON"
    assert (quotes[0]["last_close"], quotes[1]["last_close"]) == (17.5, 17.4)
    assert "last_close" not in quotes[2]          # Madrid not fetched yet


def test_one_listing_s_prices_by_symbol(client):
    body = client.get(f"/{GALP_ID}/prices?period=1m&symbol=GAL.F").json()
    assert body["ticker"] == "GAL.F"
    assert body["bars"][-1]["close"] == 17.4


def test_a_symbol_that_is_not_the_company_s_listing_is_a_404(client):
    resp = client.get(f"/{GALP_ID}/prices?symbol=EGL.LS")
    assert resp.status_code == 404
    assert "not a listing" in resp.json()["detail"]


def test_an_esef_filer_lists_its_one_symbol_as_home(client):
    quotes = client.get(f"/{MOTA_ID}/listings").json()["listings"]
    assert [(q["symbol"], q["home"]) for q in quotes] == [("EGL.LS", True)]


def test_listings_need_a_listed_company(client):
    assert client.get(f"/{UNLISTED_ID}/listings").status_code == 404
    assert client.get("/GALP.LS/listings").status_code == 404
