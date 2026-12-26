"""Monitoring for the currencies prices and filings are in.

The price layer names the currencies listings are quoted in and which of
them the currency service can't convert (a company quoted in one has no
ratios); the catalog checks that recent financial years carry a currency
and that it is an ISO code.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import json
from unittest.mock import patch

import pandas as pd

from src.data_quality.assertions.catalog import by_id
from src.data_quality.price_index import get_price_stats
from src.services.currency.client import RateSeries
from tests.dishka_fixtures import cleanup_dishka, make_test_client

INDEX = """EGL.LS:
  latest_date: '2026-11-21'
  status: in_progress
  currency: EUR
SHEL.L:
  latest_date: '2026-11-21'
  status: in_progress
  currency: GBp
NBK.KW:
  latest_date: '2026-11-21'
  status: in_progress
  currency: KWF
"""


class _Rates:
    """The currency service: EUR and pence convert, Kuwaiti fils don't."""

    def __init__(self, *_a, **_k) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def rates(self, currency, start, end):
        if currency not in ("EUR", "GBp"):
            return None
        return RateSeries("GBP" if currency == "GBp" else currency,
                          0.01 if currency == "GBp" else 1.0,
                          pd.Series(1.0, index=pd.date_range(start, end)))


def test_the_price_layer_names_currencies_that_do_not_convert(tmp_path, monkeypatch):
    (tmp_path / "_index.yml").write_text(INDEX, encoding="utf-8")
    (tmp_path / "universe_graph.json").write_text(json.dumps({
        "a": {"ticker": "EGL.LS", "listings": [{"symbol": "EGL.LS"}, {"symbol": "SHEL.L"}]},
        "b": {"ticker": "NBK.KW", "listings": [{"symbol": "NBK.KW"}]},
    }))
    monkeypatch.setenv("GMR_PRICE_DATA_DIR", str(tmp_path))
    with patch("src.api.routers.data_quality.CurrencyClient", _Rates):
        client = make_test_client()
        try:
            body = client.get("/data-quality/price-layer").json()
        finally:
            cleanup_dishka()
    assert body["listing_currencies"] == ["EUR", "GBp", "KWF"]
    assert body["listing_currencies_unconvertible"] == ["KWF"]
    check = by_id()["pipeline.listing_currencies_convertible"]
    ok, observed = check.evaluate(body)
    assert not ok
    assert "KWF" in observed


def test_the_convertible_check_passes_when_every_currency_converts():
    check = by_id()["pipeline.listing_currencies_convertible"]
    ok, observed = check.evaluate({"listing_currencies": ["EUR", "GBp"],
                                   "listing_currencies_unconvertible": []})
    assert ok
    assert "2 currencies" in observed


def test_recent_financial_years_need_a_currency():
    check = by_id()["coverage.financialyear_currency_recent"]
    assert not check.evaluate({"total": 1000, "covered": 900})[0]
    assert check.evaluate({"total": 1000, "covered": 960})[0]


def test_a_filing_currency_must_be_an_iso_code():
    check = by_id()["values.financialyear_currency_iso"]
    assert not check.evaluate({"violations": 3})[0]
    assert check.evaluate({"violations": 0})[0]


def test_known_filers_currencies_are_a_canary():
    check = by_id()["golden.filing_currencies"]
    assert check.evaluate({"found": 5})[0]
    ok, observed = check.evaluate({"found": 4})
    assert not ok
    assert "4" in observed


def test_mixed_currency_filings_stay_in_one_currency():
    check = by_id()["golden.filing_figures_in_one_currency"]
    assert check.evaluate({"found": 2})[0]
    assert not check.evaluate({"found": 1})[0]


def test_the_last_fiscal_year_must_be_loaded():
    esef = by_id()["coverage.esef_previous_fiscal_year_loaded"]
    edgar = by_id()["coverage.edgar_previous_fiscal_year_loaded"]
    assert esef.evaluate({"found": 2341})[0]
    assert not esef.evaluate({"found": 12})[0]
    assert edgar.evaluate({"found": 4125})[0]
    assert not edgar.evaluate({"found": 98})[0]


def test_home_listings_must_mostly_say_their_currency(tmp_path):
    """The price layer counts the universe's home symbols with prices and
    those with a recorded currency; the check wants 90%."""
    (tmp_path / "_index.yml").write_text(INDEX, encoding="utf-8")
    (tmp_path / "universe_graph.json").write_text(json.dumps({
        "a": {"ticker": "EGL.LS"}, "b": {"ticker": "NBK.KW"}, "c": {"ticker": "AAPL"}}))
    (tmp_path / "_index.yml").write_text(INDEX + "AAPL:\n  latest_date: '2026-11-21'\n"
                                         "  status: in_progress\n", encoding="utf-8")
    stats = get_price_stats(str(tmp_path))
    assert (stats["home_symbols_with_data"], stats["home_symbols_with_currency"]) == (3, 2)
    check = by_id()["pipeline.home_listing_currency_known"]
    ok, observed = check.evaluate(stats)
    assert not ok
    assert "2 of 3" in observed


def test_eps_scale_breaks_must_stay_rare():
    check = by_id()["values.eps_scale_consistent"]
    assert check.evaluate({"total": 7568, "hits": 661})[0]
    assert not check.evaluate({"total": 7568, "hits": 2000})[0]
