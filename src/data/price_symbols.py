"""Which Yahoo symbol holds a company's prices.

The price files are named by Yahoo symbol (``EGL.LS.csv``). A company page
asks by gmr_id: search results and the sitemap link to /company/<gmr_id>,
and its price panel requested /api/<gmr_id>/prices, a file that never
exists. So no company reached from search showed a price (2026-11-22).

The price fetcher takes its symbols from two lists, and they say which
company each symbol is for:

* ``universe_graph.json`` (etl-price-universe), keyed by gmr_id, with the
  Yahoo symbol as ``ticker``;
* the ESEF filer list ``eu_entities.json`` (esef-data-fetcher), by LEI,
  with the Yahoo symbol as ``yahoo_symbol`` (lists written before that
  field existed: ``ticker``), read the way the fetcher reads it.

A listing's currency is the one Yahoo quotes its prices in, which the
fetcher records in its index ``_index.yml`` (EUR, GBp for London's pence);
the graph's, from OpenFIGI, is often missing and never says pence.

Each file is read again when it changes.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Callable

from src.data_quality.price_index import parse_index

#: The fetcher rewrites its index after every symbol it downloads; re-read
#: it at most this often (parsing 37k entries takes ~0.1 s).
INDEX_RECHECK_S = 300.0


def _read_json(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


class _FileMap:
    """A dict built from a file, rebuilt when the file changes (looked at
    no more often than every ``recheck_s`` seconds)."""

    def __init__(self, path: str, build: Callable[[dict], dict],
                 read: Callable[[str], dict] = _read_json, recheck_s: float = 0.0) -> None:
        self._path = path
        self._load = lambda: build(read(path))
        self._recheck_s = recheck_s
        self._checked: float | None = None
        self._mtime: float | None = None
        self._data: dict = {}
        self._lock = threading.Lock()

    def get(self) -> dict:
        """The current map; empty when the file is missing or unreadable."""
        if (self._recheck_s and self._checked is not None
                and time.monotonic() - self._checked < self._recheck_s):
            return self._data
        try:
            mtime = os.stat(self._path).st_mtime
        except OSError:
            return {}
        with self._lock:
            self._checked = time.monotonic()
            if mtime != self._mtime:
                try:
                    self._data = self._load()
                except (OSError, ValueError):
                    self._data = {}
                self._mtime = mtime
            return self._data


def _universe_symbols(doc: dict) -> dict:
    return {gmr_id: entry["ticker"] for gmr_id, entry in doc.items()
            if isinstance(entry, dict) and entry.get("ticker")}


def _universe_listings(doc: dict) -> dict:
    """Each company's listings Yahoo quotes, one per venue, as the export
    wrote them (symbol, mic, venue, country, currency, home)."""
    return {gmr_id: [li for li in entry.get("listings") or []
                     if isinstance(li, dict) and li.get("symbol")]
            for gmr_id, entry in doc.items() if isinstance(entry, dict)}


def _index_currencies(index: dict) -> dict:
    """Each symbol's trading currency, as the fetcher's last download of it
    said (entries written before 2026-11-23 have none)."""
    return {symbol: entry["currency"] for symbol, entry in index.items()
            if isinstance(entry, dict) and entry.get("currency")}


def _esef_symbols(doc: dict) -> dict:
    out = {}
    for entry in doc.values():
        if not isinstance(entry, dict) or not entry.get("lei"):
            continue
        # As the price fetcher reads it: an entry with the field is read by
        # it, even when empty; its bare `ticker` is a US symbol on Yahoo.
        symbol = entry["yahoo_symbol"] if "yahoo_symbol" in entry else entry.get("ticker")
        if symbol:
            out[entry["lei"]] = symbol
    return out


class PriceSymbols:
    """The Yahoo symbol a company's prices are filed under."""

    def __init__(self, price_data_dir: str, esef_dir: str) -> None:
        self._universe = _FileMap(
            os.path.join(price_data_dir, "universe_graph.json"), _universe_symbols)
        self._listings = _FileMap(
            os.path.join(price_data_dir, "universe_graph.json"), _universe_listings)
        self._esef = _FileMap(os.path.join(esef_dir, "eu_entities.json"), _esef_symbols)
        self._currencies = _FileMap(
            os.path.join(price_data_dir, "_index.yml"), _index_currencies,
            read=parse_index, recheck_s=INDEX_RECHECK_S)

    def for_company(self, gmr_id: str, lei: str | None = None) -> str | None:
        """The graph's own choice first, then the ESEF filer list by LEI."""
        symbol = self._universe.get().get(gmr_id)
        if symbol:
            return symbol
        return self._esef.get().get(lei) if lei else None

    def currency_of(self, symbol: str | None) -> str | None:
        """The currency Yahoo quotes ``symbol`` in (EUR, GBp), as the
        fetcher recorded it; None when it hasn't. Never the graph's
        listing currency, which can't say pence."""
        return self._currencies.get().get(symbol) if symbol else None

    def listings_for(self, gmr_id: str, lei: str | None = None) -> list[dict]:
        """The company's listings with prices, home first: the universe's,
        else its one symbol (from either list) as its home. Each in the
        currency its prices are in, when the fetcher has said."""
        listings = self._listings.get().get(gmr_id)
        if not listings:
            symbol = self.for_company(gmr_id, lei)
            listings = [{"symbol": symbol, "home": True}] if symbol else []
        currencies = self._currencies.get()
        return sorted(({**li, "currency": currencies.get(li["symbol"]) or li.get("currency")}
                       for li in listings), key=lambda li: not li.get("home"))
