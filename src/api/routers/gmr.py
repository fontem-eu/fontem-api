"""
GMR API Endpoints
==================
GET /{ticker}/gmr_long   — long-term value-investing screen
GET /{ticker}/gmr_short  — short-term swing-trading screen

Both endpoints accept an optional ?summarize=true query parameter.
When summarize=true only the gmr_ratio object is returned (no per-year
table or monthly breakdown), which is useful for dashboards / alerts.

A 404 is returned when:
  • the ticker has no filings on EDGAR (GMR Long), or
  • the ticker is unknown / has no price history (GMR Short), or
  • the underlying data source raises a ValueError / LookupError.
"""
# The try/except 404 pattern is intentionally identical across all analysis
# routers — it is standard FastAPI error handling, not a shared abstraction.
# pylint: disable=duplicate-code
from __future__ import annotations

import logging
import math

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query

from src.analysis.gmr_data_source import FinancialDataSource
from src.analysis.gmr_long import GMRLong
from src.analysis.gmr_short import GMRShort
from src.api.di import normalize_company_id, resolve_company_id
from src.data.graph.neo4j_client import Neo4jClient
from src.api.schemas.gmr_long import (
    GMRLongResponse,
    GMRLongRatioSchema,
    LastDividendSchema,
    MarketSnapshotLongSchema,
    PerYearRatiosSchema,
)
from src.api.schemas.gmr_short import (
    GMRShortResponse,
    GMRShortRatioSchema,
    MarketSnapshotShortSchema,
    MonthlyBreakdownSchema,
)
from src.api.helpers import nan_to_none

logger = logging.getLogger(__name__)

router = APIRouter(tags=["GMR Analysis"])


@router.get(
    "/{ticker}/gmr_long",
    response_model=GMRLongResponse,
    response_model_exclude_none=True,
    summary="GMR Long-Term Value Screen",
    description=(
        "Runs the GMR long-term fundamental screen for a given ticker. "
        "Returns per-year ratios (P/E, P/B, ROE, NPM, D/E, Div Yield, Quick Ratio, FCF) "
        "averaged over the look-back window, plus a pass/fail verdict per ratio. "
        "Use `?years=N` (default 10, max 20) to set the historical look-back window. "
        "Add **?summarize=true** to receive only the `gmr_ratio` object."
    ),
)
@inject
def gmr_long(
    ticker: str,
    years: int = Query(default=10, ge=1, le=20, description="Number of historical fiscal years"),
    summarize: bool = Query(default=False, description="Return only the gmr_ratio object"),
    *,
    data_source: FromDishka[FinancialDataSource],
    neo4j: FromDishka[Neo4jClient],
) -> GMRLongResponse:
    """Run the GMR long-term value-investing screen for a given ticker."""
    ticker = normalize_company_id(ticker)
    company_info = resolve_company_id(ticker, neo4j)

    try:
        result = GMRLong(data_source).compute(ticker, years=years)
    except (ValueError, LookupError) as exc:
        logger.warning("404 gmr_long %s: %s", ticker, exc)
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Error in gmr_long for %s: %s", ticker, exc, exc_info=True)
        raise HTTPException(
            status_code=404,
            detail=f"No data found for ticker '{ticker}': {exc}",
        ) from exc

    if result.per_year.empty:
        logger.warning("No annual filings found for ticker '%s'", ticker)
        raise HTTPException(
            status_code=404,
            detail=f"No annual filings found for ticker '{ticker}'",
        )

    ratio = GMRLongRatioSchema(
        passes=result.passes_all,
        flags=result.flags,
        avg_pe=nan_to_none(result.avg_pe),
        avg_pb=nan_to_none(result.avg_pb),
        avg_roe=nan_to_none(result.avg_roe),
        avg_npm=nan_to_none(result.avg_npm),
        avg_debt_equity=nan_to_none(result.avg_debt_equity),
        avg_dividend_yield=nan_to_none(result.avg_dividend_yield),
        avg_quick_ratio=nan_to_none(result.avg_quick_ratio),
        avg_fcf=nan_to_none(result.avg_fcf),
    )

    if summarize:
        return GMRLongResponse(
            ticker=result.ticker,
            gmr_id=company_info.get("gmr_id"),
            company_name=company_info.get("name"),
            data_source=data_source.get_data_source_name(ticker),
            gmr_ratio=ratio,
        )

    # ── Build market snapshot ──────────────────────────────────────────
    last_div_raw = result.last_dividend or {}
    last_div = LastDividendSchema(
        date=last_div_raw.get("date"),
        amount=(
            nan_to_none(float(last_div_raw["amount"]))
            if last_div_raw.get("amount") is not None else None
        ),
    )
    snapshot = MarketSnapshotLongSchema(
        current_price=nan_to_none(result.current_price),
        avg_volume=nan_to_none(result.avg_volume) if result.avg_volume else None,
        last_dividend=last_div,
    )

    # ── Build per-year list ────────────────────────────────────────────
    per_year_list = []
    for yr, row in result.per_year.iterrows():
        per_year_list.append(PerYearRatiosSchema(
            year=int(yr),
            avg_price=nan_to_none(row.get("avg_price")),
            revenue=nan_to_none(row.get("revenue")),
            net_income=nan_to_none(row.get("net_income")),
            equity=nan_to_none(row.get("equity")),
            total_liabilities=nan_to_none(row.get("total_liabilities")),
            shares=nan_to_none(row.get("shares")),
            dividends=nan_to_none(row.get("dividends")),
            pe=nan_to_none(row.get("pe")),
            pb=nan_to_none(row.get("pb")),
            roe=nan_to_none(row.get("roe")),
            npm=nan_to_none(row.get("npm")),
            debt_equity=nan_to_none(row.get("debt_equity")),
            dividend_yield=nan_to_none(row.get("dividend_yield")),
            quick_ratio=nan_to_none(row.get("quick_ratio")),
            free_cashflow=nan_to_none(row.get("free_cashflow")),
        ))

    return GMRLongResponse(
        ticker=result.ticker,
        gmr_id=company_info.get("gmr_id"),
        company_name=company_info.get("name"),
        data_source=data_source.get_data_source_name(ticker),
        gmr_ratio=ratio,
        market_snapshot=snapshot,
        per_year=per_year_list,
    )


# ---------------------------------------------------------------------------
# GMR Short
# ---------------------------------------------------------------------------

@router.get(
    "/{ticker}/gmr_short",
    response_model=GMRShortResponse,
    response_model_exclude_none=True,
    summary="GMR Short-Term Swing Screen",
    description=(
        "Runs the GMR short-term swing-trading screen for a given ticker. "
        "Returns win probability, average VUp/VDown, 43-day MAT, diffMAT, "
        "and a per-month volatility breakdown. "
        "Add **?summarize=true** to receive only the `gmr_ratio` object."
    ),
)
@inject
def gmr_short(
    ticker: str,
    summarize: bool = Query(default=False, description="Return only the gmr_ratio object"),
    *,
    data_source: FromDishka[FinancialDataSource],
    neo4j: FromDishka[Neo4jClient],
) -> GMRShortResponse:
    """Run the GMR short-term swing-trading screen for a given ticker."""
    ticker = normalize_company_id(ticker)
    company_info = resolve_company_id(ticker, neo4j)

    try:
        result = GMRShort(data_source).compute(ticker)
    except (ValueError, LookupError) as exc:
        logger.warning("404 gmr_short %s: %s", ticker, exc)
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Error in gmr_short for %s: %s", ticker, exc, exc_info=True)
        raise HTTPException(
            status_code=404,
            detail=f"No data found for ticker '{ticker}': {exc}",
        ) from exc

    # If the data source returns an empty result (unknown ticker / no history)
    if math.isnan(result.current_price) and result.monthly_breakdown.empty:
        logger.warning("No price history found for ticker '%s'", ticker)
        raise HTTPException(
            status_code=404,
            detail=f"No price history found for ticker '{ticker}'",
        )

    ratio = GMRShortRatioSchema(
        passes=result.passes_all,
        flags=result.flags,
        win_probability=nan_to_none(result.win_probability),
        avg_v_up=nan_to_none(result.avg_v_up),
        avg_v_down=nan_to_none(result.avg_v_down),
        mat_43d=nan_to_none(result.mat_43d),
        diff_mat_pct=nan_to_none(result.diff_mat_pct),
    )

    if summarize:
        return GMRShortResponse(
            ticker=result.ticker,
            gmr_id=company_info.get("gmr_id"),
            company_name=company_info.get("name"),
            data_source=data_source.get_data_source_name(ticker),
            gmr_ratio=ratio,
        )

    snapshot = MarketSnapshotShortSchema(
        current_price=nan_to_none(result.current_price),
        avg_volume=nan_to_none(result.avg_volume) if result.avg_volume else None,
    )

    monthly = []
    for period, row in result.monthly_breakdown.iterrows():
        monthly.append(MonthlyBreakdownSchema(
            month=str(period),
            v_up=nan_to_none(row.get("v_up")),
            v_down=nan_to_none(row.get("v_down")),
        ))

    return GMRShortResponse(
        ticker=result.ticker,
        gmr_id=company_info.get("gmr_id"),
        company_name=company_info.get("name"),
        data_source=data_source.get_data_source_name(ticker),
        gmr_ratio=ratio,
        market_snapshot=snapshot,
        monthly_breakdown=monthly,
    )
