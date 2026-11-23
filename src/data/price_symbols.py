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

Each file is read again when it changes.
"""
from __future__ import annotations

import json
import os
import threading
from typing import Callable


class _FileMap:
    """A dict built from a JSON file, rebuilt when the file changes."""

    def __init__(self, path: str, build: Callable[[dict], dict]) -> None:
        self._path = path
        self._build = build
        self._mtime: float | None = None
        self._data: dict = {}
        self._lock = threading.Lock()

    def get(self) -> dict:
        """The current map; empty when the file is missing or unreadable."""
        try:
            mtime = os.stat(self._path).st_mtime
        except OSError:
            return {}
        with self._lock:
            if mtime != self._mtime:
                try:
                    with open(self._path, encoding="utf-8") as fh:
                        self._data = self._build(json.load(fh))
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

    def for_company(self, gmr_id: str, lei: str | None = None) -> str | None:
        """The graph's own choice first, then the ESEF filer list by LEI."""
        symbol = self._universe.get().get(gmr_id)
        if symbol:
            return symbol
        return self._esef.get().get(lei) if lei else None

    def listings_for(self, gmr_id: str, lei: str | None = None) -> list[dict]:
        """The company's listings with prices, home first: the universe's,
        else its one symbol (from either list) as its home."""
        listings = self._listings.get().get(gmr_id)
        if listings:
            return sorted(listings, key=lambda li: not li.get("home"))
        symbol = self.for_company(gmr_id, lei)
        return [{"symbol": symbol, "home": True}] if symbol else []
