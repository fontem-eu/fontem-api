"""
Country Indicators API Router
=============================
What a country is, in five figures, for the countries page's cards: its
people, its economy, its economy per person, its size and how developed it
is. Every figure is the newest a published dataset in the stats store has,
with its year:

- **population** on 1 January (Eurostat ``demo_r_gind3``, ``JAN``);
- **GDP** at current prices, in euros (Eurostat ``nama_10_gdp``,
  ``B1GQ`` in ``CP_MEUR``, stored in millions);
- **GDP per person**: that GDP over the year's average population, the
  mean of its 1 January and the next 1 January (the year's own 1 January
  alone when the next is not out yet). Eurostat divides by its own average
  population, so this can differ from its published per-head figure in
  the last digits;
- **area** in km², land and inland water (Eurostat ``reg_area3``,
  ``TOTAL``);
- **Human Development Index** and its rank (UNDP ``undp_hdi``).

The store keys the European countries Eurostat covers (the EU-27, EFTA and
the candidate countries), so these are the countries answered; a country
without a figure simply lacks that key.
"""
from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response

from src.api.agent_tools import agent_tool
from src.api.routers.countries import iso2
from src.stats_etl.countries import NUTS0_ALPHA3

router = APIRouter(prefix="/countries", tags=["countries"])

POPULATION = "demo_r_gind3"
GDP = "nama_10_gdp"
AREA = "reg_area3"
HDI = "undp_hdi"

#: The years read back: enough for the newest figure of a country that
#: publishes late, and the next 1 January after a GDP year.
YEARS_BACK = 6

SOURCES = [
    {"key": "population", "dataset": POPULATION, "name": "Eurostat",
     "url": "https://ec.europa.eu/eurostat/databrowser/view/demo_r_gind3/default/table",
     "unit": "people on 1 January"},
    {"key": "gdp_eur", "dataset": GDP, "name": "Eurostat",
     "url": "https://ec.europa.eu/eurostat/databrowser/view/nama_10_gdp/default/table",
     "unit": "euros, current prices"},
    {"key": "area_km2", "dataset": AREA, "name": "Eurostat",
     "url": "https://ec.europa.eu/eurostat/databrowser/view/reg_area3/default/table",
     "unit": "km², land and inland water"},
    {"key": "hdi", "dataset": HDI, "name": "UNDP Human Development Report",
     "url": "https://hdr.undp.org/data-center", "unit": "index, 0 to 1",
     "licence": "CC BY 3.0 IGO"},
]

_NO_STORE = {"description": "the stats store is not configured (STATS_DATABASE_URL unset)"}


def _source(request: Request):
    src = getattr(request.app.state, "fontem_stats_source", None)
    if src is None or not src.configured:
        raise HTTPException(status_code=503,
                            detail="stats store unavailable (STATS_DATABASE_URL unset)")
    return src


def by_year(points: list[dict[str, Any]]) -> dict[str, dict[int, float]]:
    """``{geo: {year: value}}``, empty values left out."""
    out: dict[str, dict[int, float]] = {}
    for p in points:
        if p["value"] is not None:
            out.setdefault(p["geo"], {})[p["time"].year] = float(p["value"])
    return out


def newest(series: dict[int, float] | None) -> dict[str, Any] | None:
    """The newest year's value: ``{"value", "year"}``."""
    if not series:
        return None
    year = max(series)
    return {"value": series[year], "year": year}


def per_person(gdp: dict[int, float] | None,
               population: dict[int, float] | None) -> dict[str, Any] | None:
    """The newest GDP over that year's average population (module doc).
    GDP is stored in millions of euros."""
    if not gdp or not population:
        return None
    for year in sorted(gdp, reverse=True):
        start = population.get(year)
        if not start:
            continue
        end = population.get(year + 1)
        people = (start + end) / 2 if end else start
        return {"value": round(gdp[year] * 1e6 / people, 2), "year": year}
    return None


def indicators(population: dict[int, float] | None, gdp: dict[int, float] | None,
               area: dict[int, float] | None, hdi: dict[int, float] | None,
               rank: dict[int, float] | None) -> dict[str, Any]:
    """One country's figures; a key per figure it has."""
    out: dict[str, Any] = {}
    if found := newest(population):
        out["population"] = {**found, "value": int(found["value"])}
    if found := newest(gdp):
        out["gdp_eur"] = {**found, "value": round(found["value"] * 1e6)}
    if found := per_person(gdp, population):
        out["gdp_per_person_eur"] = found
    if found := newest(area):
        out["area_km2"] = found
    if found := newest(hdi):
        ranked = (rank or {}).get(found["year"])
        out["hdi"] = {**found, "rank": int(ranked) if ranked else None}
    return out


@router.get(
    "/indicators",
    responses={503: _NO_STORE},
    openapi_extra=agent_tool(
        name="country_indicators",
        when=("the user asks a European country's population, GDP, GDP per person, "
              "area or Human Development Index, or compares countries by them"),
        group="statistics"),
)
def country_indicators(request: Request, response: Response) -> dict[str, Any]:
    """Population, GDP, GDP per person, area and Human Development Index
    (with its rank) of every European country the stats store covers, each
    the newest figure with its year."""
    src = _source(request)
    geos = tuple(sorted(NUTS0_ALPHA3))
    since = date.today().year - YEARS_BACK
    population = by_year(src.fetch_points(
        POPULATION, geo=geos, since=since, dims={"indic_de": ("JAN",)}))
    gdp = by_year(src.fetch_points(
        GDP, geo=geos, since=since, dims={"unit": ("CP_MEUR",), "na_item": ("B1GQ",)}))
    area = by_year(src.fetch_points(
        AREA, geo=geos, since=since, dims={"unit": ("KM2",), "landuse": ("TOTAL",)}))
    hdi_points = src.fetch_points(HDI, geo=geos, since=since,
                                  dims={"indicator": ("hdi", "hdi_rank")})
    hdi = by_year([p for p in hdi_points if p["dimensions"]["indicator"] == "hdi"])
    rank = by_year([p for p in hdi_points if p["dimensions"]["indicator"] == "hdi_rank"])

    countries = []
    for geo in geos:
        figures = indicators(population.get(geo), gdp.get(geo), area.get(geo),
                             hdi.get(geo), rank.get(geo))
        if figures:
            code = NUTS0_ALPHA3[geo]
            countries.append({"code": code, "iso2": iso2(code), **figures})
    response.headers["Cache-Control"] = "public, max-age=3600"
    return {"countries": countries, "sources": SOURCES}
