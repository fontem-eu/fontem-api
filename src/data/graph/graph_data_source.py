"""
Graph Data Source
==================
FinancialDataSource backed by Neo4j (entities + financials) and NFS CSVs
(price time series).  Replaces RoutingDataSource + EsefDataSource +
LiveDataSource once fully operational.
"""
from __future__ import annotations

import logging

import pandas as pd

from ...analysis.gmr_data_source import FinancialDataSource, MarketSnapshot
from ..north_america.local_edgar_fetcher import LocalEdgarFetcher
from ..north_america.local_price_fetcher import LocalPriceFetcher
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
    "cash": "cash_and_equivalents",
    "interest_expense": "interest_expense",
    "income_tax_expense": "income_tax_expense",
    "depreciation_amortization": "depreciation_amortization",
}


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
    ) -> None:
        self._neo4j = neo4j_client
        self._prices = LocalPriceFetcher(price_data_dir)
        self._symbols = PriceSymbols(price_data_dir, esef_data_dir)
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

    def get_annual_fundamentals(  # pylint: disable=too-many-locals
        self, ticker: str, years: int = 10,
    ) -> dict:
        """Fetch financials from Neo4j; fall back to EDGAR for US tickers.

        Accepts both ticker symbols and gmr_id UUIDs.
        """
        uuid_re = r'^[0-9a-f]{8}-[0-9a-f]{4}-'
        import re  # pylint: disable=import-outside-toplevel

        with self._neo4j.session() as session:
            if re.match(uuid_re, ticker, re.IGNORECASE):
                # Look up by gmr_id directly
                rows = session.run(
                    """
                    MATCH (c:Company {gmr_id: $gid})-[:REPORTED]->(f:FinancialYear)
                    RETURN f ORDER BY f.year DESC LIMIT $years
                    """,
                    gid=ticker, years=years,
                ).data()
            else:
                # One company's years: a ticker can name several companies
                # (one per venue), and one company several listings; the
                # join used to repeat each year per listing and mix the
                # companies' years. The one with the latest year wins.
                rows = session.run(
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

    def get_annual_avg_prices(
        self, ticker: str, years: int = 10,
    ) -> pd.Series:
        """Annual average prices from local CSV."""
        return self._prices.get_annual_avg_prices(
            ticker, period=f"{min(years, 10)}y"
        )

    def get_annual_dividends(self, ticker: str) -> pd.Series:
        """Dividends from price CSV (if available)."""
        return self._prices.get_annual_dividends(ticker)

    def get_price_history(
        self, ticker: str, period: str = "1y",
    ) -> pd.DataFrame:
        """Price history from NFS CSV."""
        return self._prices.get_history(ticker, period=period)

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

    def get_market_snapshot(self, ticker: str) -> MarketSnapshot:
        """Company metadata from graph + price data from CSV."""
        snap = self._prices.get_snapshot(ticker)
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
            market_cap=snap.get("market_cap"),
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
