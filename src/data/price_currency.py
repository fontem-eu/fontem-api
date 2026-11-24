"""Share prices in the currency a company's filings are in.

A price is in the currency its listing trades in, as Yahoo reports it (the
price fetcher's index: EUR, GBp for London's pence). A company's figures
are in the currency its filing gives (FinancialYear.currency). Ratios that
put the two together (P/E, P/B, market cap against net debt) need one
currency, so prices are converted into the filing's, day by day, with the
ECB rates the currency service serves. When either currency isn't known
there is no conversion and so no ratio: a guessed currency makes a P/E a
hundred times off (pence read as pounds).
"""
from __future__ import annotations

import threading
import time
from datetime import date

import numpy as np
import pandas as pd

#: Past rates don't change; today's appears once a day. Ask again after this.
RATES_TTL_S = 6 * 3600.0


class PriceConverter:
    """Converts listing prices into a filing's currency with the currency
    service's daily rates (``CurrencyClient.rates``)."""

    def __init__(self, client, ttl_s: float = RATES_TTL_S) -> None:
        self._client = client
        self._ttl_s = ttl_s
        self._cache: dict[tuple[str, date, date], tuple[float, object]] = {}
        self._lock = threading.Lock()

    def _rates(self, currency: str, start: date, end: date):
        key = (currency, start, end)
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < self._ttl_s:
                return hit[1]
        series = self._client.rates(currency, start, end)
        with self._lock:
            self._cache[key] = (time.monotonic(), series)
        return series

    def factors(self, listing: str, filing: str, start: date, end: date) -> pd.Series | None:
        """By calendar day from ``start`` to ``end``, what a price in
        ``listing`` (a Yahoo code: EUR, GBp) is multiplied by to be in
        ``filing`` (ISO 4217). None when either currency has no rates."""
        days = pd.date_range(start, end, freq="D")
        if listing == filing:
            return pd.Series(1.0, index=days)
        quoted = self._rates(listing, start, end)
        filed = self._rates(filing, start, end)
        if quoted is None or filed is None:
            return None
        if quoted.currency == filed.currency:  # GBp prices, GBP filing
            return pd.Series(quoted.scale / filed.scale, index=days)
        # rate = units per EUR: price/rate_quoted is EUR, x rate_filed is the filing's
        ratio = filed.rates.reindex(days) / quoted.rates.reindex(days)
        return ratio * (quoted.scale / filed.scale)

    def in_filing_currency(self, closes: pd.Series, listing: str | None,
                           filing_by_year: pd.Series) -> pd.Series:
        """``closes`` (by day) in the currency of each day's fiscal year's
        filing (``filing_by_year``: year -> ISO code). Days whose year has
        no filing currency, or that no rate covers, are NaN; all of them
        when the listing's currency isn't known."""
        out = pd.Series(np.nan, index=closes.index, dtype=float)
        if not listing or closes.empty:
            return out
        years = closes.index.year
        for code in set(filing_by_year.dropna()):
            mask = years.isin([int(y) for y, c in filing_by_year.items() if c == code])
            if not mask.any():
                continue
            days = closes.index[mask]
            factor = self.factors(listing, code, days.min().date(), days.max().date())
            if factor is not None:
                out[mask] = closes[mask].to_numpy() * factor.reindex(days.normalize()).to_numpy()
        return out
