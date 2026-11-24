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
    assert not ok and "KWF" in observed


def test_the_convertible_check_passes_when_every_currency_converts():
    check = by_id()["pipeline.listing_currencies_convertible"]
    ok, observed = check.evaluate({"listing_currencies": ["EUR", "GBp"],
                                   "listing_currencies_unconvertible": []})
    assert ok and "2 currencies" in observed


def test_recent_financial_years_need_a_currency():
    check = by_id()["coverage.financialyear_currency_recent"]
    assert not check.evaluate({"total": 1000, "covered": 900})[0]
    assert check.evaluate({"total": 1000, "covered": 960})[0]


def test_a_filing_currency_must_be_an_iso_code():
    check = by_id()["values.financialyear_currency_iso"]
    assert not check.evaluate({"violations": 3})[0]
    assert check.evaluate({"violations": 0})[0]
