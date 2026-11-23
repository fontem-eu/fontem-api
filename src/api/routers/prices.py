"""
Price History Endpoint
=======================
GET /{ticker}/prices

Returns daily OHLCV price bars for a given ticker from local CSV files.
The ticker may be a company's gmr_id, as a company page asks: it is read
under the Yahoo symbol the price universe (or the ESEF filer list) files
that company's prices under, and the response names that symbol.

Query parameters:
  period — one of: 1m, 6m, 1y, 3y, 5y, all  (default: 1y)
  symbol — with a gmr_id: which of the company's listings (default: its home)

GET /{gmr_id}/listings
A company's listings with prices, one per venue, home first, each with its
venue, country, currency and latest close.

Response includes:
  • ticker    — normalised symbol
  • name      — company name from EDGAR (null if not found)
  • exchange  — exchange from EDGAR (null if not found)
  • period    — echoed query param
  • bars      — list of daily OHLCV dicts

A 404 is returned when no local price data exists for the ticker.
"""
# pylint: disable=duplicate-code
from __future__ import annotations

import logging
import re
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query

from src.analysis.gmr_data_source import FinancialDataSource
from src.api.schemas.prices import ListingQuote, ListingsResponse, PriceBar, PricesResponse

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Prices"])

# A company page asks by gmr_id (search results link to /company/<gmr_id>).
_GMR_ID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)

# Maps the user-facing period strings to the LocalPriceFetcher period strings.
_PERIOD_MAP: dict[str, str] = {
    "1m":  "1mo",
    "6m":  "6mo",
    "1y":  "1y",
    "3y":  "3y",
    "5y":  "5y",
    "10y": "10y",
    "all": "max",
}


def _lookup_company(
    data_source: FinancialDataSource, ticker: str
) -> tuple[str | None, str | None]:
    """Return (name, exchange) from the EDGAR ticker list, or (None, None)."""
    try:
        tickers = data_source.get_available_tickers()
        for entry in tickers:
            if entry.get("symbol", "").upper() == ticker:
                return entry.get("name"), entry.get("exchange")
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    return None, None


@router.get(
    "/{ticker}/prices",
    response_model=PricesResponse,
    response_model_exclude_none=True,
    responses={404: {"description": (
        "No price data for the ticker, or no listed symbol for the company "
        "the gmr_id names.")}},
    summary="OHLCV Price History",
    description=(
        "Returns daily OHLCV price bars for a given ticker from locally "
        "cached CSV data.  Use `?period=` to select the look-back window: "
        "**1m** (1 month, default for the UI), **6m**, **1y**, **3y**, **5y**, "
        "or **all** (full history).  A 404 is returned when no local CSV "
        "exists for the requested ticker."
    ),
)
@inject
def get_prices(
    ticker: str,
    period: str = Query(
        default="1y",
        description="Look-back period: 1m, 6m, 1y, 3y, 5y, all",
    ),
    symbol: Annotated[str | None, Query(
        description="With a gmr_id: one of the company's listing symbols "
                    "(GET /{gmr_id}/listings); default its home listing",
    )] = None,
    *,
    data_source: FromDishka[FinancialDataSource],
) -> PricesResponse:
    """Return OHLCV price bars for a given ticker, or for a company's gmr_id."""
    known_name = None
    if _GMR_ID.match(ticker):
        # The files are named by Yahoo symbol; a gmr_id never names one.
        if symbol:
            listings, known_name = data_source.price_listings_for(ticker.lower())
            if symbol.upper() not in {li["symbol"].upper() for li in listings}:
                raise HTTPException(
                    status_code=404,
                    detail=f"'{symbol}' is not a listing of company '{ticker}'",
                )
        else:
            symbol, known_name = data_source.price_symbol_for(ticker.lower())
        if not symbol:
            raise HTTPException(
                status_code=404,
                detail=f"No listed symbol with prices for company '{ticker}'",
            )
        ticker = symbol
    ticker = ticker.upper()
    internal_period = _PERIOD_MAP.get(period, "1y")

    try:
        df = data_source.get_price_history(ticker, period=internal_period)
    except (ValueError, LookupError) as exc:
        logger.warning("404 prices %s: %s", ticker, exc)
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if df is None or df.empty:
        raise HTTPException(
            status_code=404,
            detail=f"No price data found for ticker '{ticker}'",
        )

    if known_name:
        name, exchange = known_name, None
    else:
        name, exchange = _lookup_company(data_source, ticker)

    bars = [
        PriceBar(
            date=str(dt.date()),
            open=float(row["Open"]),
            high=float(row["High"]),
            low=float(row["Low"]),
            close=float(row["Close"]),
            volume=float(row["Volume"]),
        )
        for dt, row in df.iterrows()
    ]

    return PricesResponse(
        ticker=ticker,
        data_source=data_source.get_data_source_name(ticker),
        name=name,
        exchange=exchange,
        period=period,
        bars=bars,
    )


def _last_close(data_source: FinancialDataSource, symbol: str) -> tuple[float | None, str | None]:
    """The latest close on file for a symbol, and its date; None without one."""
    try:
        df = data_source.get_price_history(symbol.upper(), period="1mo")
    except (ValueError, LookupError):
        return None, None
    if df is None or df.empty:
        return None, None
    return float(df["Close"].iloc[-1]), str(df.index[-1].date())


@router.get(
    "/{gmr_id}/listings",
    response_model_exclude_none=True,
    responses={404: {"description": "Not a gmr_id, or a company with no listing with prices."}},
    summary="A company's listings with prices",
    description=(
        "Every listing of the company that has a Yahoo Finance symbol, one per "
        "trading venue, home listing first: the venue (MIC, name, country), "
        "the currency its prices are in, as Yahoo quotes it (GBp: pence "
        "sterling), and the latest close on file. Ask "
        "`/{gmr_id}/prices?symbol=` for one listing's price history."
    ),
)
@inject
def get_listings(
    gmr_id: str,
    *,
    data_source: FromDishka[FinancialDataSource],
) -> ListingsResponse:
    """A company's listings with prices, home first."""
    if not _GMR_ID.match(gmr_id):
        raise HTTPException(status_code=404, detail=f"'{gmr_id}' is not a gmr_id")
    listings, name = data_source.price_listings_for(gmr_id.lower())
    if not listings:
        raise HTTPException(
            status_code=404, detail=f"No listing with prices for company '{gmr_id}'")
    quotes = []
    for li in listings:
        close, day = _last_close(data_source, li["symbol"])
        quotes.append(ListingQuote(
            symbol=li["symbol"], mic=li.get("mic"), venue=li.get("venue"),
            country=li.get("country"), currency=li.get("currency"),
            home=bool(li.get("home")), regulated=li.get("regulated"),
            last_close=close, last_date=day))
    return ListingsResponse(gmr_id=gmr_id.lower(), name=name, listings=quotes)
