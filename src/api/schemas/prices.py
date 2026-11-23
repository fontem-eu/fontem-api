"""
Pydantic schemas for the price history endpoint.
"""
from __future__ import annotations


from pydantic import BaseModel


class PriceBar(BaseModel):
    """One daily OHLCV bar."""
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float


class ListingQuote(BaseModel):
    """One listing of a company with prices: a symbol on a venue."""
    symbol: str
    mic: str | None = None
    venue: str | None = None
    country: str | None = None
    currency: str | None = None
    home: bool = False
    regulated: bool | None = None
    last_close: float | None = None
    last_date: str | None = None


class ListingsResponse(BaseModel):
    """A company's listings with prices, home first."""
    gmr_id: str
    name: str | None = None
    listings: list[ListingQuote]


class PricesResponse(BaseModel):
    """Full prices response for a ticker."""
    ticker: str
    data_source: str | None = None
    name: str | None = None
    exchange: str | None = None
    period: str
    bars: list[PriceBar]
