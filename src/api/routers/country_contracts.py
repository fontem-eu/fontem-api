"""
Country Public Contracts API Router
===================================
What a country's public buyers awarded, per year, and where each contract is
published: in TED, the EU's journal, only above its thresholds; in the
country's own register, where one is loaded (Portugal's BASE, France's DECP);
or in both, matched to each other.

Computed nightly by the search-rank job (src/etl/country_contracts.py, which
says how contracts and money are counted) and read here as stored.
"""
from __future__ import annotations

import functools
from typing import Any

import psycopg
from fastapi import APIRouter, HTTPException

from src.api.agent_tools import agent_tool
from src.api.routers.countries import _cached, _normalise, iso2
from src.data.sitemap_lists import dsn
from src.etl.registry import discover

router = APIRouter(prefix="/countries", tags=["countries"])

#: The loader behind each register, and TED's.
PRODUCERS = {"base-pt": "load_base_pt", "decp-fr": "load_decp_fr"}
TED = "load_ted_contracts"

_NO_STORE = {"description": "the search store is not configured"}


@functools.lru_cache(maxsize=8)
def sources(registers: tuple[str, ...]) -> tuple[dict, ...]:
    """The published sources, as the loaders themselves declare them."""
    by_producer = {d.producer: d for d in discover()}
    wanted = [TED, *(PRODUCERS[r] for r in registers if r in PRODUCERS)]
    return tuple(ref for p in wanted if p in by_producer for ref in by_producer[p].references)


def _stored(target: str, code: str) -> dict[str, Any]:
    """The stored profile. A missing one raises, so that the answer cache
    does not hold on to it past the run that makes it."""
    missing = HTTPException(status_code=404, detail="no public contracts known for this country")
    with psycopg.connect(target, connect_timeout=5) as conn:
        # Before the first nightly run after a deploy there is no table.
        if not conn.execute(
                "SELECT to_regclass('search.country_contracts') IS NOT NULL").fetchone()[0]:
            raise missing
        row = conn.execute("SELECT profile, computed_at FROM search.country_contracts "
                           "WHERE country = %s", (code,)).fetchone()
    if row is None:
        raise missing
    return {**row[0], "computed_at": row[1].isoformat()}


@router.get(
    "/{code}/contracts",
    responses={404: {"description": "no public contracts known for this country"},
               422: {"description": "the country code is not alpha-3"}, 503: _NO_STORE},
    openapi_extra=agent_tool(
        name="country_public_contracts",
        when=("the user asks how much a country's public buyers spend on contracts per year, "
              "what share is awarded without a call for tenders, how much of it is published "
              "in TED or only in the national register (Portugal's BASE, France's DECP), or "
              "who the largest public buyers and suppliers of a country are"),
        group="contracts"),
)
def country_contracts(code: str) -> dict[str, Any]:
    """Public contracts of one country's buyers, per year of signature (or of
    publication, where no signature date is given).

    Per year, contracts and euros: `ted` (published in TED only), `both` (in
    TED and matched to the national register), `register` (only in the
    register); the three add up to all. `no_call` is the part awarded without
    a call for tenders, out of `call_known`, the contracts whose procedure
    says. `framework` is the part that is framework agreements, whose amount
    is a ceiling, not money spent.

    `top_buyers` and `top_suppliers` rank by euros over all years; a contract
    won by a group counts for each member. Amounts the data-quality checks do
    not trust are left out of the euros and kept in the counts."""
    code = _normalise(code)
    target = dsn()
    if not target:
        raise HTTPException(status_code=503, detail="search store unavailable")
    found = _cached(("contracts", code), lambda: _stored(target, code))
    return {**found, "iso2": iso2(code), "sources": sources(tuple(found["registers"]))}
