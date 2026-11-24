"""
Graph Data Source
==================
FinancialDataSource backed by Neo4j (entities + financials) and NFS CSVs
(price time series).  Replaces RoutingDataSource + EsefDataSource +
LiveDataSource once fully operational.
"""
from __future__ import annotations

import logging
import re

import pandas as pd

from ...analysis.fundamentals import trusted_implied_shares
from ...analysis.gmr_data_source import FinancialDataSource, MarketSnapshot
from ...services.currency import CurrencyClient
from ..north_america.local_edgar_fetcher import LocalEdgarFetcher
from ..north_america.local_price_fetcher import LocalPriceFetcher
from ..price_currency import PriceConverter
from ..price_symbols import PriceSymbols
from .neo4j_client import Neo4jClient

logger = logging.getLogger(__name__)

_FUNDAMENTALS_KEYS = [
    "revenue", "gross_profit", "operating_income", "net_income",
    "total_assets", "total_liabilities", "equity",
    "operating_cashflow", "capex", "free_cashflow",
    "current_assets", "current_liabilities",
    "inventory", "prepaid_expenses", "shares_outstanding", "eps",
    "long_term_debt", "cash_and_equivalents",
    "depreciation_amortization", "interest_expense", "income_tax_expense",
]

# Mapping from FinancialYear Neo4j properties to our standard keys
_NEO4J_PROP_MAP = {
    "revenue": "revenue",
    "gross_profit": "gross_profit",
    "operating_income": "operating_income",
    "net_income": "net_income",
    "total_assets": "total_assets",
    "total_liabilities": "total_liabilities",
    "equity": "equity",
    "operating_cashflow": "operating_cashflow",
    "capex": "capex",
    "free_cashflow": "free_cashflow",
    "current_assets": "current_assets",
    "current_liabilities": "current_liabilities",
    "inventory": "inventory",
    "prepaid_expenses": "prepaid_expenses",
    "shares_outstanding": "shares_outstanding",
    "eps": "eps",
    "long_term_debt": "long_term_debt",
    # The sink writes `cash_and_equivalents` (both loaders send that key);
    # this map read `cash`, which no FinancialYear has, so no analysis ever
    # saw a company's cash.
    "cash_and_equivalents": "cash_and_equivalents",
    "interest_expense": "interest_expense",
    "income_tax_expense": "income_tax_expense",
    "depreciation_amortization": "depreciation_amortization",
}


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-", re.IGNORECASE)


def _year_currencies(rows: list[dict]) -> pd.Series:
    """The ISO 4217 code each FinancialYear's amounts are in, by year
    (descending); years whose filing gave none are left out."""
    by_year = {row["f"]["year"]: row["f"]["currency"] for row in rows
               if row["f"].get("year") is not None and row["f"].get("currency")}
    series = pd.Series(by_year, dtype=object)
    return series.sort_index(ascending=False) if by_year else series


class GraphDataSource(FinancialDataSource):
    """
    Production data source backed by Neo4j (company/financial data)
    and NFS CSV files (price time series).

    Neo4j is the primary and authoritative source for all financial data.
    LocalEdgarFetcher is a degraded fallback for the ~3K listed companies
    whose XBRL filings couldn't be bulk-loaded. This fallback will be
    removed once all companies have FinancialYear nodes.
    """

    def __init__(
        self,
        neo4j_client: Neo4jClient,
        price_data_dir: str,
        edgar_data_dir: str | None = None,
        esef_data_dir: str = "/esef-data/esef",
        currency_client: CurrencyClient | None = None,
    ) -> None:
        self._neo4j = neo4j_client
        self._prices = LocalPriceFetcher(price_data_dir)
        self._symbols = PriceSymbols(price_data_dir, esef_data_dir)
        # A page waits on these calls; rates are cached (price_currency).
        self._fx = PriceConverter(currency_client or CurrencyClient(timeout_s=5))
        self._edgar = None
        if edgar_data_dir:
            try:
                self._edgar = LocalEdgarFetcher(edgar_data_dir)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.warning(
                    "EDGAR fallback unavailable: %s — Neo4j-only mode", exc,
                )
        logger.info(
            "GraphDataSource ready (EDGAR fallback: %s)",
            "enabled" if self._edgar else "disabled",
        )

    # ------------------------------------------------------------------
    # FinancialDataSource interface
    # ------------------------------------------------------------------

    def _year_rows(self, ticker: str, years: int) -> list[dict]:
        """The company's FinancialYear rows, newest first: by gmr_id, or
        for a ticker the company with the latest year."""
        with self._neo4j.session() as session:
            if _UUID.match(ticker):
                return session.run(
                    """
                    MATCH (c:Company {gmr_id: $gid})-[:REPORTED]->(f:FinancialYear)
                    RETURN f ORDER BY f.year DESC LIMIT $years
                    """,
                    gid=ticker, years=years,
                ).data()
            # One company's years: a ticker can name several companies
            # (one per venue), and one company several listings; the
            # join used to repeat each year per listing and mix the
            # companies' years. The one with the latest year wins.
            return session.run(
                """
                MATCH (:Listing {ticker: $ticker})<-[:LISTED_AS]-(c)
                WITH DISTINCT c
                MATCH (c)-[:REPORTED]->(f:FinancialYear)
                WITH c, max(f.year) AS latest
                ORDER BY latest DESC, c.gmr_id LIMIT 1
                MATCH (c)-[:REPORTED]->(f:FinancialYear)
                RETURN f ORDER BY f.year DESC LIMIT $years
                """,
                ticker=ticker, years=years,
            ).data()

    def get_annual_fundamentals(
        self, ticker: str, years: int = 10,
    ) -> dict:
        """Fetch financials from Neo4j; fall back to EDGAR for US tickers.

        Accepts both ticker symbols and gmr_id UUIDs.
        """
        rows = self._year_rows(ticker, years)
        if rows:
            return self._rows_to_fundamentals(rows)

        # Fallback: EDGAR for US tickers without graph financials
        if self._edgar:
            try:
                return self._edgar.fetch_fundamentals(ticker, years=years)
            except (ValueError, FileNotFoundError) as exc:
                logger.debug(
                    "EDGAR fallback failed for %s: %s", ticker, exc
                )

        return {k: pd.Series(dtype=float) for k in _FUNDAMENTALS_KEYS}

    def _price_symbol(self, ticker: str) -> str | None:
        """The Yahoo symbol of the company's prices: for a gmr_id the price
        universe's home listing (else the ESEF filer list's); a ticker is
        its own."""
        if _UUID.match(ticker):
            return self.price_symbol_for(ticker.lower())[0]
        return ticker

    def get_annual_avg_prices(
        self, ticker: str, years: int = 10,
    ) -> pd.Series:
        """Mean close per calendar year, in the currency of that fiscal
        year's filing (see price_currency). Years whose filing or listing
        currency isn't known have none."""
        symbol = self._price_symbol(ticker)
        if not symbol:
            return pd.Series(dtype=float)
        closes = self._prices.get_history(symbol, period=f"{min(years, 10)}y")["Close"]
        converted = self._fx.in_filing_currency(
            closes, self._symbols.currency_of(symbol),
            _year_currencies(self._year_rows(ticker, max(years, 10)))).dropna()
        if converted.empty:
            return pd.Series(dtype=float)
        annual = converted.groupby(converted.index.year).mean().sort_index(ascending=False)
        annual.index = annual.index.astype(int)
        return annual

    def get_annual_dividends(self, ticker: str) -> pd.Series:
        """Dividends from price CSV (if available)."""
        return self._prices.get_annual_dividends(ticker)

    def get_price_history(
        self, ticker: str, period: str = "1y",
    ) -> pd.DataFrame:
        """Price history from NFS CSV, in the listing's own currency."""
        return self._prices.get_history(self._price_symbol(ticker) or ticker, period=period)

    def price_symbol_for(self, gmr_id: str) -> tuple[str | None, str | None]:
        """(Yahoo symbol, name) of the company's prices: the price
        universe's choice by gmr_id, else the ESEF filer list by its LEI."""
        with self._neo4j.session() as session:
            row = session.run(
                "MATCH (c:Company|InvestmentFund {gmr_id: $gid}) "
                "RETURN c.lei AS lei, c.name AS name LIMIT 1",
                gid=gmr_id,
            ).single()
        if row is None:
            return None, None
        return self._symbols.for_company(gmr_id, row["lei"]), row["name"]

    def price_listings_for(self, gmr_id: str) -> tuple[list[dict], str | None]:
        """(listings, name): the company's listings with a Yahoo symbol, one
        per venue, home first."""
        with self._neo4j.session() as session:
            row = session.run(
                "MATCH (c:Company|InvestmentFund {gmr_id: $gid}) "
                "RETURN c.lei AS lei, c.name AS name LIMIT 1",
                gid=gmr_id,
            ).single()
        if row is None:
            return [], None
        return self._symbols.listings_for(gmr_id, row["lei"]), row["name"]

    def _market_cap(self, ticker: str, symbol: str, listing: str | None) -> float | None:
        """The latest close x the latest filing's shares, in that filing's
        currency. Shares as filed, else the ones its EPS implies (ESEF
        reports tag EPS, rarely a share count) when they agree with the
        company's other years. None when a currency, the price or the
        shares are missing."""
        rows = self._year_rows(ticker, 10)
        if not rows or not listing:
            return None
        latest = rows[0]["f"]
        filing = latest.get("currency")
        implied = trusted_implied_shares(
            {r["f"]["year"]: r["f"].get("net_income") for r in rows},
            {r["f"]["year"]: r["f"].get("eps") for r in rows})
        shares = latest.get("shares_outstanding") or implied.get(latest.get("year"))
        # Its last close is the snapshot's price, however old.
        hist = self._prices.get_history(symbol, period="10y")
        if not filing or not shares or hist.empty:
            return None
        day = hist.index[-1].date()
        factor = self._fx.factors(listing, filing, day, day)
        if factor is None or pd.isna(factor.iloc[0]):
            return None
        return float(hist["Close"].iloc[-1] * factor.iloc[0] * shares)

    def get_market_snapshot(self, ticker: str) -> MarketSnapshot:
        """Company metadata from graph + price data from CSV. Prices in the
        listing's currency; the market cap in the latest filing's."""
        symbol = self._price_symbol(ticker) or ticker
        snap = self._prices.get_snapshot(symbol)
        listing = self._symbols.currency_of(symbol)
        return MarketSnapshot(
            current_price=snap.get("current_price") or None,
            avg_volume=snap.get("avg_volume") or None,
            shares_outstanding=snap.get("shares_outstanding"),
            last_dividend_date=(
                snap.get("last_dividend", {}).get("date")
            ),
            last_dividend_amount=(
                snap.get("last_dividend", {}).get("amount")
            ),
            splits=snap.get("splits", pd.Series(dtype=float)),
            latest_quarter=snap.get("latest_quarter") or {},
            beta=snap.get("beta"),
            week_52_high=snap.get("week_52_high"),
            week_52_low=snap.get("week_52_low"),
            market_cap=self._market_cap(ticker, symbol, listing),
            currency=listing,
        )

    def get_data_source_name(self, ticker: str) -> str:
        """Return 'esef' or 'edgar' based on FinancialYear.source."""
        with self._neo4j.session() as session:
            row = session.run(
                """
                MATCH (l:Listing {ticker: $ticker})<-[:LISTED_AS]-(c)
                      -[:REPORTED]->(f:FinancialYear)
                RETURN f.source AS source LIMIT 1
                """,
                ticker=ticker,
            ).single()
        if row and row["source"]:
            return row["source"].lower()
        # Fallback: check if it's a known US listing
        with self._neo4j.session() as session:
            row = session.run(
                """
                MATCH (l:Listing {ticker: $ticker})<-[:LISTED_AS]-(c)
                RETURN c.country AS country LIMIT 1
                """,
                ticker=ticker,
            ).single()
        if row and row["country"] == "US":
            return "edgar"
        return "esef"

    # ------------------------------------------------------------------
    # Ticker discovery
    # ------------------------------------------------------------------

    def get_available_tickers(self) -> list[dict]:
        """Return all listings from the graph."""
        with self._neo4j.session() as session:
            # One row per company and ticker, however many venues list it.
            rows = session.run("""
                MATCH (c:Company)-[:LISTED_AS]->(l:Listing)
                WITH c, l.ticker AS ticker, collect(l)[0] AS l
                RETURN c.gmr_id AS gmr_id,
                       ticker, ticker AS symbol,
                       c.name AS name, l.exchange AS exchange,
                       c.country AS country, l.currency AS currency,
                       l.active AS is_active
            """).data()
        result = []
        for r in rows:
            r["search_name"] = (
                f"{r.get('name', '')} {r.get('ticker', '')}".lower()
            )
            r["search_keywords"] = r["search_name"]
            r["data_source"] = (
                "esef" if r.get("currency") != "USD" else "edgar"
            )
            result.append(r)
        return result

    def search_tickers(
        self, query: str, limit: int = 10,
    ) -> list[dict]:
        """Full-text search on company name + ticker."""
        if not query:
            return self.get_available_tickers()[:limit]

        with self._neo4j.session() as session:
            rows = session.run(
                """
                MATCH (c:Company)-[:LISTED_AS]->(l:Listing)
                WHERE toLower(c.name) CONTAINS toLower($q)
                   OR toLower(l.ticker) CONTAINS toLower($q)
                WITH c, l.ticker AS ticker, collect(l)[0] AS l
                RETURN c.gmr_id AS gmr_id,
                       ticker, ticker AS symbol,
                       c.name AS name, l.exchange AS exchange,
                       c.country AS country, l.currency AS currency,
                       l.active AS is_active
                LIMIT $limit
                """,
                q=query, limit=limit,
            ).data()

        result = []
        for r in rows:
            r["search_name"] = (
                f"{r.get('name', '')} {r.get('ticker', '')}".lower()
            )
            r["search_keywords"] = r["search_name"]
            r["data_source"] = (
                "esef" if r.get("currency") != "USD" else "edgar"
            )
            result.append(r)
        return result

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _rows_to_fundamentals(rows: list[dict]) -> dict:
        """Convert Neo4j FinancialYear rows to the standard dict format."""
        data: dict[str, dict[int, float | None]] = {
            k: {} for k in _FUNDAMENTALS_KEYS
        }

        for row in rows:
            f = row["f"]
            year = f.get("year")
            if year is None:
                continue
            for neo4j_prop, key in _NEO4J_PROP_MAP.items():
                val = f.get(neo4j_prop)
                if val is not None:
                    data[key][year] = val

        result: dict[str, pd.Series] = {"currency": _year_currencies(rows)}
        for key in _FUNDAMENTALS_KEYS:
            if data[key]:
                series = pd.Series(data[key], dtype=float)
                series.index = series.index.astype(int)
                series = series.sort_index(ascending=False)
                result[key] = series
            else:
                result[key] = pd.Series(dtype=float)

        return result
