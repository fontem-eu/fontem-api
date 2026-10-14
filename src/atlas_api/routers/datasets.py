"""GET /datasets — catalog list. GET /datasets/{code}/slice-stats."""
from __future__ import annotations

import json
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request

from src.atlas_api.schemas import DatasetSummary, SliceStats, YearAvailability
from src.api.agent_tools import agent_tool

router = APIRouter(tags=["atlas"])


def _dimensions(raw: str | None) -> dict | None:
    """The `dimensions` query parameter: one slice, as a JSON object."""
    if raw is None:
        return None
    try:
        dims = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"invalid dimensions JSON: {exc}") from exc
    if not isinstance(dims, dict):
        raise HTTPException(status_code=400, detail="dimensions must be a JSON object")
    return dims


Level = Annotated[int | None, Query(
    ge=0, le=9, description="Only this NUTS level (0..3; 7 = EU aggregates).")]
Dimensions = Annotated[str | None, Query(
    description='Exactly one slice, e.g. {"sex":"T","unit":"NR"}.')]
_BAD_DIMENSIONS = {400: {"description": "`dimensions` is not a JSON object."}}


def _stats_source(request: Request):
    src = request.app.state.fontem_stats_source
    if not src.configured:
        raise HTTPException(
            status_code=503,
            detail="stats store unavailable (STATS_DATABASE_URL unset)",
        )
    return src


@router.get("/datasets",
    openapi_extra=agent_tool(
        name="list_datasets",
        when=("the user asks what statistics exist, or you need a dataset code before "
              "reading values"),
        group="statistics", core=True))
def list_datasets(request: Request) -> list[DatasetSummary]:
    """Every enabled dataset + its last successful sync.

    Slice stats are NOT embedded here — migration datasets have tens
    of thousands of dimension combinations and the embed pushed the
    response to 57 MB. Use `/datasets/{code}/slice-stats` to fetch
    bounds for a single dataset on demand.
    """
    return [DatasetSummary(**row) for row in _stats_source(request).list_datasets()]


@router.get("/datasets/{code}/slice-stats", response_model=list[SliceStats],
            responses=_BAD_DIMENSIONS)
def list_slice_stats(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    code: str, request: Request,
    nuts_level: Level = None,
    dimensions: Dimensions = None,
    limit: Annotated[int | None, Query(
        ge=1, le=50_000, description="At most this many slices.")] = None,
) -> list[SliceStats]:
    """Per-(dimension-slice) value distribution for one dataset, richest first.

    `nuts_level` keeps the slices the dataset has at that level,
    `dimensions` exactly one slice, `limit` the first N: the migration
    cubes carry tens of thousands of slices. Returns an empty list when
    the slice-stats table is missing or hasn't been backfilled yet —
    frontend falls back to per-data bounds and still renders the new
    palette + null layer.
    """
    rows = _stats_source(request).fetch_slice_stats(
        code, nuts_level=nuts_level, dimensions=_dimensions(dimensions), limit=limit)
    return [SliceStats(**row) for row in rows]


@router.get(
    "/datasets/{code}/availability",

    openapi_extra=agent_tool(
        name="dataset_year_coverage",
        when=("you need to know which years and regions a dataset actually covers before "
              "quoting a trend"),
        group="statistics"),
    response_model=list[YearAvailability],
    responses=_BAD_DIMENSIONS,
)
def list_year_availability(
    code: str, request: Request,
    nuts_level: Level = None,
    dimensions: Dimensions = None,
) -> list[YearAvailability]:
    """Per-(nuts_level, slice, year) coverage for one dataset.

    Drives the Atlas "hide low-coverage years/datasets" toggles. Narrow it
    with `nuts_level` and `dimensions`: unfiltered, a migration cube is
    over a million rows. Returns [] if the sidecar table is missing — the
    toggles then no-op rather than failing the dataset picker.
    """
    rows = _stats_source(request).fetch_year_availability(
        code, nuts_level=nuts_level, dimensions=_dimensions(dimensions))
    return [YearAvailability(**row) for row in rows]
