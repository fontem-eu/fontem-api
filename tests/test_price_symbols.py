"""The two lists that say which Yahoo symbol a company's prices are under."""
from __future__ import annotations

import json
import os

from src.data.price_symbols import PriceSymbols


def _write(path, doc, mtime=None):
    path.write_text(json.dumps(doc), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def test_the_esef_list_is_read_the_way_the_price_fetcher_reads_it(tmp_path):
    """yahoo_symbol when the entry has the field, even empty (its bare
    ticker is a US symbol on Yahoo); lists older than the field: ticker."""
    _write(tmp_path / "eu_entities.json", {
        "EGL": {"lei": "L-EGL", "ticker": "EGL", "yahoo_symbol": "EGL.LS"},
        "SOM": {"lei": "L-SOM", "ticker": "SOM", "yahoo_symbol": None},
        "OLD.PA": {"lei": "L-OLD", "ticker": "OLD.PA"},
    })
    symbols = PriceSymbols(str(tmp_path), str(tmp_path))
    assert symbols.for_company("any", "L-EGL") == "EGL.LS"
    assert symbols.for_company("any", "L-SOM") is None
    assert symbols.for_company("any", "L-OLD") == "OLD.PA"


def test_the_graph_universe_comes_first_and_is_reread_when_it_changes(tmp_path):
    _write(tmp_path / "eu_entities.json", {"E": {"lei": "L1", "yahoo_symbol": "ESEF.PA"}})
    _write(tmp_path / "universe_graph.json", {"g1": {"ticker": "GRAPH.PA"}}, mtime=1_000_000)
    symbols = PriceSymbols(str(tmp_path), str(tmp_path))
    assert symbols.for_company("g1", "L1") == "GRAPH.PA"
    _write(tmp_path / "universe_graph.json", {"g1": {"ticker": "MOVED.AS"}}, mtime=2_000_000)
    assert symbols.for_company("g1", "L1") == "MOVED.AS"


def test_missing_lists_answer_nothing(tmp_path):
    assert PriceSymbols(str(tmp_path / "no"), str(tmp_path / "none")).for_company("g", "L") is None


# The fetcher's index as yaml.dump writes it (keys sorted).
INDEX = """BYG.L:
  currency: GBp
  earliest_date: '2005-01-04'
  error_count: 0
  latest_date: '2026-11-21'
  status: in_progress
EGL.LS:
  currency: EUR
  earliest_date: '2004-01-02'
  error_count: 0
  latest_date: '2026-11-21'
  status: in_progress
OLD.PA:
  earliest_date: '2010-01-04'
  error_count: 0
  latest_date: '2026-11-21'
  status: in_progress
"""


def test_a_listing_is_in_the_currency_its_prices_are_in(tmp_path):
    """The fetcher's index says what Yahoo quotes each symbol in: it fills
    a listing the graph gave no currency, and corrects London's pounds to
    the pence its prices are in. Without a word from the fetcher, the
    graph's currency stands."""
    (tmp_path / "_index.yml").write_text(INDEX, encoding="utf-8")
    _write(tmp_path / "universe_graph.json", {"g1": {"ticker": "EGL.LS", "listings": [
        {"symbol": "BYG.L", "currency": "GBP"},
        {"symbol": "EGL.LS", "currency": None, "home": True},
        {"symbol": "OLD.PA", "currency": "EUR"}]}})
    listings = PriceSymbols(str(tmp_path), str(tmp_path)).listings_for("g1")
    assert [(li["symbol"], li["currency"]) for li in listings] == [
        ("EGL.LS", "EUR"), ("BYG.L", "GBp"), ("OLD.PA", "EUR")]


def test_a_company_known_by_one_symbol_has_its_currency_too(tmp_path):
    (tmp_path / "_index.yml").write_text(INDEX, encoding="utf-8")
    _write(tmp_path / "eu_entities.json", {"E": {"lei": "L1", "yahoo_symbol": "EGL.LS"}})
    assert PriceSymbols(str(tmp_path), str(tmp_path)).listings_for("g", "L1") == [
        {"symbol": "EGL.LS", "home": True, "currency": "EUR"}]
