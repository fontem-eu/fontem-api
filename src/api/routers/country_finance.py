"""
Country Public Finance API Router
=================================
What a member state's government spends and raises, and how it taxes
wealth, from the stats store, each part from the source that publishes it:

- **budget** (Eurostat ``gov_10a_main``): general government (S13) total
  expenditure, total revenue and the balance, as a share of GDP and in
  euros, every year since 1995.
- **spending** (``gov_10a_exp``): expenditure by function (COFOG: social
  protection, health, education ...), newest year. Eurostat publishes it a
  year after the totals.
- **revenue** (``gov_10a_taxag``): taxes and social contributions by kind,
  for general government and the EU institutions together (S13_S212), the
  standard measure of a country's tax burden.
- **wealth_taxes** (OECD ``oecd_tax_revenue``): property taxes split into
  recurrent taxes on immovable property (4100), on net wealth (4200:
  individuals 4210, companies 4220) and on estates, inheritance and gifts
  (4300), as a share of GDP and of all tax revenue, since 1990. Only 4210
  is a wealth tax on people; Luxembourg's 2.8% of GDP under 4200 is a levy
  on companies.
- **tax_havens** (EU Tax Observatory): financial wealth the country's
  residents hold offshore and where, the profits multinationals shift out
  and the corporate tax that costs, and the effective tax rates on
  capital, labour and profits since 1965. In US dollars or as fractions,
  as published.
- **compare**: each headline figure ranked among the member states.

Every share is a fraction (0.573 is 57.3%). Each part carries its own
year: the sources publish on different calendars. A part the store holds
nothing for is null.
"""
from __future__ import annotations

import os
import statistics
from datetime import date
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request

from src.api.agent_tools import agent_tool
from src.api.routers.countries import MEMBER_STATES, iso2
from src.api.ttl_cache import cached_for
from src.stats_etl.countries import NUTS0_ALPHA3

router = APIRouter(prefix="/countries", tags=["countries"])

GOV_MAIN = "gov_10a_main"
GOV_EXP = "gov_10a_exp"
GOV_TAX = "gov_10a_taxag"
OECD_TAX = "oecd_tax_revenue"
OFFSHORE = "taxobs_offshore_wealth"
PROFIT = "taxobs_profit_shifting"
EFFECTIVE = "taxobs_effective_tax"

#: General government expenditure by function, COFOG divisions.
FUNCTIONS = ("GF01", "GF02", "GF03", "GF04", "GF05", "GF06", "GF07", "GF08",
             "GF09", "GF10")
#: Taxes and contributions by kind; together they are the total less the
#: taxes assessed but unlikely to be collected (D995).
REVENUE_TOTAL = "D2_D5_D91_D61_M_D995"
REVENUE_PARTS = ("D2", "D51", "D59", "D91", "D61")
#: OECD property-tax categories, total tax revenue first.
OECD_CATEGORIES = ("_T", "T_4000", "T_4100", "T_4200", "T_4210", "T_4220", "T_4300")
OFFSHORE_LOCATIONS = ("americ", "asian", "europe", "swiss")
EFFECTIVE_RATES = {"Capital_tax_rate": "capital", "Labor_tax_rate": "labour",
                   "Corporate_tax_rate": "corporate", "Total_tax_NDP": "total_ndp"}

SOURCES = [
    {"dataset": GOV_MAIN, "name": "Eurostat, government finance statistics",
     "url": "https://ec.europa.eu/eurostat/databrowser/view/gov_10a_main/default/table"},
    {"dataset": GOV_EXP, "name": "Eurostat, expenditure by function (COFOG)",
     "url": "https://ec.europa.eu/eurostat/databrowser/view/gov_10a_exp/default/table"},
    {"dataset": GOV_TAX, "name": "Eurostat, tax aggregates",
     "url": "https://ec.europa.eu/eurostat/databrowser/view/gov_10a_taxag/default/table"},
    {"dataset": OECD_TAX, "name": "OECD, Global Revenue Statistics (CC BY 4.0)",
     "url": "https://data-explorer.oecd.org/"},
    {"dataset": OFFSHORE, "name": "EU Tax Observatory, Atlas of the Offshore World",
     "url": "https://atlas-offshore-world.org/"},
]

_NOT_FOUND = {"description": "not a country with public-finance data in the store"}
_NO_STORE = {"description": "the stats store is not configured (STATS_DATABASE_URL unset)"}

#: Member states: the store's NUTS-0 code to alpha-3.
_MEMBER_GEO = {n0: a3 for n0, a3 in NUTS0_ALPHA3.items() if a3 in MEMBER_STATES}


def store_geo(code: str) -> str | None:
    """Alpha-3 to the store's NUTS-0 code, for a member state."""
    return next((geo for geo, a3 in _MEMBER_GEO.items() if a3 == code), None)


# ── Shaping ───────────────────────────────────────────────────────

Point = dict[str, Any]


def _year(p: Point) -> int:
    return p["time"].year


def _pct(value: float | None) -> float | None:
    """A percentage as published (57.3) to a fraction (0.573)."""
    return None if value is None else round(value / 100, 6)


def _keyed(points: list[Point], *dims: str) -> dict[tuple, dict[int, float]]:
    """{(dimension values...): {year: value}}."""
    out: dict[tuple, dict[int, float]] = {}
    for p in points:
        key = tuple(p["dimensions"].get(d) for d in dims)
        out.setdefault(key, {})[_year(p)] = p["value"]
    return out


def _newest_with(series: dict[tuple, dict[int, float]], key: tuple) -> int | None:
    years = series.get(key)
    return max(years) if years else None


def budget_profile(points: list[Point]) -> dict[str, Any] | None:
    """Expenditure, revenue and balance (gov_10a_main, S13): the newest year
    that has all three, in euros and of GDP, and the share of GDP each year.

    All three, because a country can publish its spending before its
    revenue: in 2026-11 Eurostat holds Denmark's expenditure for 2024 and
    2025 but its revenue and balance only to 2023. The newest year with
    expenditure alone would show a budget with no revenue."""
    by = _keyed(points, "na_item", "unit")
    spending = by.get(("TE", "PC_GDP"), {})
    complete = [y for y in spending
                if all(y in by.get((item, "PC_GDP"), {}) for item in ("TR", "B9"))]
    year = max(complete, default=None) or _newest_with(by, ("TE", "PC_GDP"))
    if year is None:
        return None

    def at(item: str, unit: str, y: int = year) -> float | None:
        return by.get((item, unit), {}).get(y)

    def eur(item: str) -> float | None:
        value = at(item, "MIO_EUR")
        return None if value is None else round(value * 1e6, 0)

    history = [{"year": y,
                "expenditure_gdp": _pct(at("TE", "PC_GDP", y)),
                "revenue_gdp": _pct(at("TR", "PC_GDP", y)),
                "balance_gdp": _pct(at("B9", "PC_GDP", y))}
               for y in sorted(by.get(("TE", "PC_GDP"), {}))]
    return {
        "year": year,
        "expenditure_eur": eur("TE"), "expenditure_gdp": _pct(at("TE", "PC_GDP")),
        "revenue_eur": eur("TR"), "revenue_gdp": _pct(at("TR", "PC_GDP")),
        "balance_eur": eur("B9"), "balance_gdp": _pct(at("B9", "PC_GDP")),
        "history": history,
    }


def spending_profile(points: list[Point]) -> dict[str, Any] | None:
    """Expenditure by function (gov_10a_exp, S13, TE), the newest year with a
    total: euros, share of all spending and of GDP, largest first."""
    by = _keyed(points, "cofog99", "unit")
    year = _newest_with(by, ("TOTAL", "MIO_EUR"))
    if year is None:
        return None

    def at(cofog: str, unit: str) -> float | None:
        return by.get((cofog, unit), {}).get(year)

    functions = []
    for cofog in FUNCTIONS:
        eur = at(cofog, "MIO_EUR")
        if eur is None:
            continue
        functions.append({"function": cofog, "eur": round(eur * 1e6, 0),
                          "share": _pct(at(cofog, "PC_TOT")),
                          "gdp": _pct(at(cofog, "PC_GDP"))})
    functions.sort(key=lambda f: f["eur"], reverse=True)
    return {"year": year, "total_eur": round(at("TOTAL", "MIO_EUR") * 1e6, 0),
            "total_gdp": _pct(at("TOTAL", "PC_GDP")), "functions": functions}


def revenue_profile(points: list[Point]) -> dict[str, Any] | None:
    """Taxes and social contributions (gov_10a_taxag, S13_S212), the newest
    year with a total, by kind, largest first: euros and share of GDP."""
    by = _keyed(points, "na_item", "unit")
    year = _newest_with(by, (REVENUE_TOTAL, "PC_GDP"))
    if year is None:
        return None

    def at(item: str, unit: str) -> float | None:
        return by.get((item, unit), {}).get(year)

    def eur(item: str) -> float | None:
        value = at(item, "MIO_EUR")
        return None if value is None else round(value * 1e6, 0)

    parts = [{"item": item, "eur": eur(item), "gdp": _pct(at(item, "PC_GDP"))}
             for item in REVENUE_PARTS if at(item, "PC_GDP") is not None]
    # Largest first, like spending.
    parts.sort(key=lambda p: p["gdp"], reverse=True)
    return {"year": year, "total_eur": eur(REVENUE_TOTAL),
            "total_gdp": _pct(at(REVENUE_TOTAL, "PC_GDP")), "parts": parts}


def wealth_tax_profile(points: list[Point]) -> dict[str, Any] | None:
    """OECD property taxes for general government (S13), the newest year with
    total tax revenue: each category's share of GDP and of all tax revenue,
    and its amount in national currency (UNIT_MULT applied). With the share
    of GDP of the three kinds every year, and the last year a net-wealth tax
    on individuals raised anything."""
    by = _keyed(points, "standard_revenue", "unit_measure")
    year = _newest_with(by, ("_T", "PT_B1GQ"))
    if year is None:
        return None
    amounts = {(p["dimensions"]["standard_revenue"], _year(p)):
               (p["value"] * 10 ** int(p["dimensions"].get("unit_mult") or 0),
                p["dimensions"].get("currency"))
               for p in points if p["dimensions"].get("unit_measure") == "XDC"}

    categories = []
    for code in OECD_CATEGORIES:
        gdp = by.get((code, "PT_B1GQ"), {}).get(year)
        if gdp is None:
            continue
        amount, currency = amounts.get((code, year), (None, None))
        categories.append({
            "category": code, "gdp": _pct(gdp),
            "share_of_tax": _pct(by.get((code, "PT_OTR_SECTOR"), {}).get(year)),
            "amount": None if amount is None else round(amount, 0),
            "currency": currency if currency and currency != "_Z" else None,
        })
    individuals = by.get(("T_4210", "PT_B1GQ"), {})
    history = [{"year": y,
                **{key: _pct(by.get((code, "PT_B1GQ"), {}).get(y))
                   for code, key in (("T_4100", "property"), ("T_4200", "net_wealth"),
                                     ("T_4300", "inheritance"))}}
               for y in sorted(by.get(("_T", "PT_B1GQ"), {}))]
    return {
        "year": year, "categories": categories, "history": history,
        "individual_wealth_tax_last_year": max(
            (y for y, v in individuals.items() if v > 0), default=None),
    }


def tax_haven_profile(offshore: list[Point], profit: list[Point],
                      effective: list[Point]) -> dict[str, Any] | None:
    """The EU Tax Observatory's three files for one country, each its newest
    year; null when none has anything."""
    parts: dict[str, Any] = {"offshore": None, "profit_shifting": None,
                             "effective_tax": None}
    held = _keyed(offshore, "indicator")
    year = _newest_with(held, ("total",))
    if year is not None:
        parts["offshore"] = {
            "year": year, "total_usd_bn": held[("total",)][year],
            "by_location": {loc: held.get((loc,), {}).get(year)
                            for loc in OFFSHORE_LOCATIONS},
            "attracted_usd_bn": held.get(("total_attracted",), {}).get(year)}

    shifted = _keyed(profit, "indicator", "counterpart")
    year = max((y for (ind, _), ys in shifted.items() for y in ys
                if ind in ("profits_shifted", "shifted_profits")), default=None)
    if year is not None:
        def world(ind: str) -> float | None:
            return shifted.get((ind, "World"), {}).get(year)
        parts["profit_shifting"] = {
            "year": year,
            "profits_shifted_usd_bn": world("profits_shifted"),
            "tax_lost_usd_bn": world("tax_lost"),
            "corp_tax_lost": world("corp_tax_lost"),
            "eu_havens_share": _share(shifted, year, "profits_shifted", "EU_Havens"),
            # A tax haven is on the receiving end: what it gains.
            "profits_received_usd_bn": world("shifted_profits"),
            "tax_gained_usd_bn": world("tax_won"),
        }

    rates = _keyed(effective, "indicator")
    years = sorted({y for ys in rates.values() for y in ys})
    if years:
        def rate_row(y: int) -> dict[str, Any]:
            return {key: rates.get((ind,), {}).get(y) for ind, key in EFFECTIVE_RATES.items()}
        parts["effective_tax"] = {"year": years[-1], **rate_row(years[-1]),
                                  "history": [{"year": y, **rate_row(y)} for y in years]}
    return parts if any(parts.values()) else None


def _share(shifted: dict[tuple, dict[int, float]], year: int, indicator: str,
           counterpart: str) -> float | None:
    """The part of the profits shifted that went to ``counterpart``."""
    part = shifted.get((indicator, counterpart), {}).get(year)
    whole = shifted.get((indicator, "World"), {}).get(year)
    return None if part is None or not whole else round(part / whole, 4)


# ── Comparison ────────────────────────────────────────────────────

#: Headline figures ranked across the member states: key, dataset, the
#: slice (one value per dimension), and how a stored value becomes the
#: figure. Rank 1 is the highest.
COMPARE: tuple[tuple[str, str, dict[str, str], Callable[[float], float]], ...] = (
    ("expenditure_gdp", GOV_MAIN, {"sector": "S13", "na_item": "TE", "unit": "PC_GDP"}, _pct),
    ("revenue_gdp", GOV_MAIN, {"sector": "S13", "na_item": "TR", "unit": "PC_GDP"}, _pct),
    ("balance_gdp", GOV_MAIN, {"sector": "S13", "na_item": "B9", "unit": "PC_GDP"}, _pct),
    ("tax_gdp", GOV_TAX, {"sector": "S13_S212", "na_item": REVENUE_TOTAL, "unit": "PC_GDP"},
     _pct),
    ("property_tax_gdp", OECD_TAX,
     {"sector": "S13", "standard_revenue": "T_4100", "unit_measure": "PT_B1GQ"}, _pct),
    ("net_wealth_tax_gdp", OECD_TAX,
     {"sector": "S13", "standard_revenue": "T_4200", "unit_measure": "PT_B1GQ"}, _pct),
    ("inheritance_tax_gdp", OECD_TAX,
     {"sector": "S13", "standard_revenue": "T_4300", "unit_measure": "PT_B1GQ"}, _pct),
    ("corp_tax_lost", PROFIT, {"indicator": "corp_tax_lost", "counterpart": "World"},
     lambda v: v),
    ("capital_tax_rate", EFFECTIVE, {"indicator": "Capital_tax_rate"}, lambda v: v),
)

#: A country's figure counts in the ranking when it is no more than this
#: many years older than the newest any member has: a 2019 deficit is not
#: ranked against 2025's.
COMPARE_WINDOW = 2


def rank_members(points: list[Point], convert: Callable[[float], float]) -> dict[str, dict]:
    """Each member's newest figure, its rank (1 = highest) among the members
    with a recent one, how many those are, and their median."""
    newest: dict[str, Point] = {}
    for p in points:
        if p["geo"] in _MEMBER_GEO and (p["geo"] not in newest
                                        or _year(p) > _year(newest[p["geo"]])):
            newest[p["geo"]] = p
    if not newest:
        return {}
    latest = max(_year(p) for p in newest.values())
    figures = {geo: (convert(p["value"]), _year(p)) for geo, p in newest.items()
               if _year(p) >= latest - COMPARE_WINDOW}
    values = [v for v, _ in figures.values()]
    median = round(statistics.median(values), 6)
    return {geo: {"value": value, "year": year,
                  "rank": 1 + sum(1 for v in values if v > value),
                  "of": len(values), "median": median}
            for geo, (value, year) in figures.items()}


#: How long the member ranking is reused, in seconds (0: not at all).
RANKS_TTL_ENV = "COUNTRY_FINANCE_CACHE_SECONDS"


def _ranks_ttl() -> float:
    try:
        return float(os.environ.get(RANKS_TTL_ENV, 3600))
    except ValueError:
        return 3600.0


@cached_for(_ranks_ttl)
def _member_ranks(src) -> dict[str, dict[str, dict]]:
    """{metric: {geo: rank row}} for every COMPARE figure, read once an hour:
    the sources publish yearly, and each figure reads all 27 members."""
    since = date.today().year - 8
    geos = tuple(_MEMBER_GEO)
    ranks = {}
    for key, dataset, slice_, convert in COMPARE:
        points = src.fetch_points(dataset, geo=geos, since=since,
                                  dims={k: (v,) for k, v in slice_.items()})
        ranks[key] = rank_members(points, convert)
    return ranks


def compare_for(ranks: dict[str, dict[str, dict]], geo: str) -> list[dict[str, Any]]:
    return [{"key": key, **ranks[key][geo]} for key, *_ in COMPARE
            if geo in ranks.get(key, {})]


# ── Reads ─────────────────────────────────────────────────────────

def _source(request: Request):
    src = getattr(request.app.state, "fontem_stats_source", None)
    if src is None or not src.configured:
        raise HTTPException(status_code=503,
                            detail="stats store unavailable (STATS_DATABASE_URL unset)")
    return src


def _read_profile(src, geo: str) -> dict[str, Any]:
    """Every part for one country. Spending reads only its last years: the
    dataset holds some 475,000 rows per country."""
    recent = date.today().year - 4
    return {
        "budget": budget_profile(src.fetch_points(GOV_MAIN, geo=(geo,), dims={
            "sector": ("S13",), "na_item": ("TE", "TR", "B9"),
            "unit": ("PC_GDP", "MIO_EUR")})),
        "spending": spending_profile(src.fetch_points(GOV_EXP, geo=(geo,), since=recent, dims={
            "sector": ("S13",), "na_item": ("TE",), "cofog99": ("TOTAL", *FUNCTIONS),
            "unit": ("MIO_EUR", "PC_TOT", "PC_GDP")})),
        "revenue": revenue_profile(src.fetch_points(GOV_TAX, geo=(geo,), since=recent, dims={
            "sector": ("S13_S212",), "na_item": (REVENUE_TOTAL, *REVENUE_PARTS),
            "unit": ("MIO_EUR", "PC_GDP")})),
        "wealth_taxes": wealth_tax_profile(src.fetch_points(OECD_TAX, geo=(geo,), dims={
            "sector": ("S13",), "standard_revenue": OECD_CATEGORIES,
            "unit_measure": ("PT_B1GQ", "PT_OTR_SECTOR", "XDC")})),
        "tax_havens": tax_haven_profile(
            src.fetch_points(OFFSHORE, geo=(geo,), dims={
                "indicator": ("total", "total_attracted", *OFFSHORE_LOCATIONS)}),
            src.fetch_points(PROFIT, geo=(geo,), dims={
                "indicator": ("profits_shifted", "tax_lost", "corp_tax_lost",
                              "shifted_profits", "tax_won"),
                "counterpart": ("World", "EU_Havens")}),
            src.fetch_points(EFFECTIVE, geo=(geo,), dims={
                "indicator": tuple(EFFECTIVE_RATES)})),
    }


@router.get(
    "/{code}/public-finance",
    responses={404: _NOT_FOUND, 503: _NO_STORE},
    openapi_extra=agent_tool(
        name="country_public_finance",
        when=("the user asks what an EU member state's government spends or raises, "
              "its deficit, what it spends on, how much tax it collects and of what "
              "kind, whether and how much it taxes wealth, property or inheritance, "
              "how much of its residents' wealth is offshore, how much corporate tax "
              "it loses to profit shifting, or its effective tax rates on capital and "
              "labour; or wants a country's budget as the yardstick for a tax scenario"),
        group="statistics"),
)
def country_public_finance(code: str, request: Request) -> dict[str, Any]:
    """One member state's public finances. ``budget``: expenditure, revenue
    and balance (Eurostat), newest year in euros and of GDP, and of GDP
    since 1995. ``spending``: expenditure by function. ``revenue``: taxes
    and social contributions by kind. ``wealth_taxes``: OECD property,
    net-wealth (individuals 4210, companies 4220) and inheritance taxes, of
    GDP and of all tax revenue. ``tax_havens``: offshore financial wealth,
    profit shifting and effective tax rates (EU Tax Observatory, US dollars
    or fractions). ``compare``: each headline figure's rank among the
    member states (1 = highest) with the median. Shares are fractions; each
    part has its own year; a part with no data is null."""
    alpha = code.upper()
    geo = store_geo(alpha)
    if geo is None:
        raise HTTPException(status_code=404,
                            detail="public-finance data covers EU member states only")
    src = _source(request)
    profile = _read_profile(src, geo)
    if not any(profile.values()):
        raise HTTPException(status_code=404,
                            detail="no public-finance data loaded for this country")
    return {"code": alpha, "iso2": iso2(alpha), **profile,
            "compare": compare_for(_member_ranks(src), geo), "sources": SOURCES}
