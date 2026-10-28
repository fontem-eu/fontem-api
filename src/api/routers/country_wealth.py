"""
Country Wealth API Router
=========================
How wealth is distributed in each EU member state, from the two sources
the stats store holds, side by side and never blended:

- **WID.world** (``wid_hweal_dist``, ``wid_macro``): net personal wealth
  of adults aged 20+, a couple's wealth split equally between them, by
  percentile group down to the top 0.001%, yearly. All 27 members; for
  eight of them the series reach back into the 19th century. Amounts are
  in local currency at constant prices of WID's base year, converted here
  to euros at that year's market rate, so a Polish and a French figure
  compare.
- **ECB distributional wealth accounts** (``ecb_dwa``): household net
  wealth by wealth group, quarterly from 2009, for the 21 members the ECB
  covers (the euro area and Hungary), with what each group's wealth is
  made of: housing, business, deposits, shares, funds, insurance, debt.

The unit differs (an adult against a household) and so do the methods:
the ECB scales a household survey to the national accounts, WID adds tax
data and rich lists at the top. Their top-10% shares differ by several
points for the same country, and both are right about what they measure.
Every answer names its unit and source; nothing here averages the two.

WID is credited as WID.world (it publishes no licence; the owner decided
to publish the series, credited). The ECB's figures are "Source: ECB
statistics", passed on as published, only rescaled from the stated unit
multiplier.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any

import pycountry
from fastapi import APIRouter, HTTPException, Request

from src.api.agent_tools import agent_tool
from src.api.routers.countries import MEMBER_STATES, iso2

router = APIRouter(prefix="/countries", tags=["countries"])

WID_DIST = "wid_hweal_dist"
WID_MACRO = "wid_macro"
ECB_DWA = "ecb_dwa"

#: WID groups a profile shows, bottom to top. p0p100 is everyone, for the
#: national average.
WID_GROUPS = ("p0p50", "p50p90", "p90p100", "p99p100", "p99.9p100",
              "p99.99p100", "p99.999p100")
_WID_ALL = ("p0p100",) + WID_GROUPS
#: The groups whose share a timeline and the EU comparison carry.
WID_TIMELINE = ("p0p50", "p50p90", "p90p100", "p99p100")
_WID_KEYS = {"p0p50": "bottom50", "p50p90": "middle40", "p90p100": "top10",
             "p99p100": "top1"}
_GROUP = re.compile(r"^p([\d.]+)p([\d.]+)$")

#: ECB groups that partition the households, bottom to top: B50 is D1-D5.
ECB_GROUPS = ("B50", "D6", "D7", "D8", "D9", "D10")
_ECB_SHARES = {"T10": "top10", "T5": "top5", "B50": "bottom50"}
#: What a group's gross wealth is made of (ECB INSTR_ASSET, asset side).
#: They add up to its total assets (F_NNA): NUN is housing, NUB the
#: non-financial business wealth, F51M unlisted shares and other equity
#: (the ECB's "financial business wealth").
ECB_ASSETS = {
    "NUN": "housing", "NUB": "business", "F51M": "unlisted_equity",
    "F511": "listed_shares", "F52": "fund_shares", "F2M": "deposits",
    "F3": "debt_securities", "F62": "life_insurance",
}
#: And its debts (liability side, stored negative).
ECB_LIABILITIES = {"F4B": "mortgages", "F4X": "other_loans"}

#: Store geo codes are Eurostat's: Greece is EL.
_TO_STORE = {"GR": "EL"}
_FROM_STORE = {"EL": "GR"}

SOURCES = [
    {"dataset": WID_DIST, "name": "WID.world", "url": "https://wid.world",
     "unit": "adult aged 20+, a couple's wealth split equally"},
    {"dataset": ECB_DWA, "name": "ECB statistics (distributional wealth accounts)",
     "url": "https://data.ecb.europa.eu/data/datasets/DWA", "unit": "household"},
]

_NOT_FOUND = {"description": "not an EU member state, or no wealth data loaded for it"}
_NO_STORE = {"description": "the stats store is not configured (STATS_DATABASE_URL unset)"}


def store_geo(code: str) -> str | None:
    """Alpha-3 to the store's code (Eurostat two-letter), members only."""
    if code not in MEMBER_STATES:
        return None
    two = iso2(code)
    return _TO_STORE.get(two, two) if two else None


def alpha3(geo: str) -> str | None:
    """The store's code back to alpha-3."""
    country = pycountry.countries.get(alpha_2=_FROM_STORE.get(geo, geo))
    return country.alpha_3 if country else None


def group_fraction(group: str) -> float:
    """``p99.9p100`` → 0.001: how much of the population the group is."""
    match = _GROUP.match(group)
    if match is None:
        raise ValueError(f"not a WID percentile group: {group}")
    return round((float(match.group(2)) - float(match.group(1))) / 100, 8)


def quarter(day: date) -> str:
    """The ECB's period for a stored quarter start: 1 Apr 2026 → 2026-Q2."""
    return f"{day.year}-Q{(day.month - 1) // 3 + 1}"


def _scaled(point: dict[str, Any]) -> float:
    """An ECB value in units, applying its stated multiplier (6: millions)."""
    return point["value"] * 10 ** int(point["dimensions"].get("unit_mult") or 0)


# ── WID ───────────────────────────────────────────────────────────

def euro_rate(macro: list[dict[str, Any]]) -> tuple[int | None, float]:
    """WID's base year (the one its price index is 1 in) and the local
    currency per euro in it. WID's amounts are at that year's prices, so
    one rate converts the whole history. Without an index, the newest year
    and rate; without either, euro and no year."""
    index = {p["time"].year: p["value"] for p in macro
             if p["dimensions"].get("series") == "inyixx"}
    rates = {p["time"].year: p["value"] for p in macro
             if p["dimensions"].get("series") == "xlceux"}
    base = next((y for y, v in sorted(index.items()) if abs(v - 1) < 1e-9), None)
    if base is None and rates:
        base = max(rates)
    return base, rates.get(base, 1.0) if base is not None else 1.0


def adults_by_year(macro: list[dict[str, Any]]) -> dict[int, float]:
    return {p["time"].year: p["value"] for p in macro
            if p["dimensions"].get("series") == "npopul"}


def _wid_value(dist: list[dict[str, Any]], year: int, series: str, group: str) -> float | None:
    return next((p["value"] for p in dist if p["time"].year == year
                 and p["dimensions"].get("series") == series
                 and p["dimensions"].get("percentile") == group), None)


def wid_timeline(dist: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The share of each timeline group, one row per year."""
    years: dict[int, dict[str, Any]] = {}
    for p in dist:
        dims = p["dimensions"]
        key = _WID_KEYS.get(dims.get("percentile"))
        if dims.get("series") != "shweal" or key is None:
            continue
        years.setdefault(p["time"].year, {"year": p["time"].year})[key] = round(p["value"], 6)
    return [years[y] for y in sorted(years)]


def wid_profile(dist: list[dict[str, Any]], macro: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The newest year's groups (share, average, entry threshold, how many
    adults), in euros at base-year prices, and every year's shares."""
    shares = [p for p in dist if p["dimensions"].get("series") == "shweal"]
    if not shares:
        return None
    year = max(p["time"].year for p in shares)
    price_year, rate = euro_rate(macro)
    adults = adults_by_year(macro).get(year)
    latest: dict[tuple[str, str], float] = {
        (p["dimensions"]["series"], p["dimensions"]["percentile"]): p["value"]
        for p in dist if p["time"].year == year}

    def eur(series: str, group: str) -> float | None:
        value = latest.get((series, group))
        return None if value is None else round(value / rate, 2)

    groups = []
    for group in WID_GROUPS:
        if ("shweal", group) not in latest:
            continue
        fraction = group_fraction(group)
        groups.append({
            "group": group, "fraction": fraction,
            "share": round(latest[("shweal", group)], 6),
            "average_eur": eur("ahweal", group),
            # The bottom 50% has no entry threshold worth showing: it is
            # the poorest adult's (negative) net worth.
            "threshold_eur": None if group == "p0p50" else eur("thweal", group),
            "adults": None if adults is None else round(adults * fraction),
        })
    return {
        "year": year, "price_year": price_year, "currency": "EUR",
        "adults": None if adults is None else round(adults),
        "average_eur": eur("ahweal", "p0p100"),
        "groups": groups,
        "history": wid_timeline(dist),
    }


# ── ECB ───────────────────────────────────────────────────────────

def ecb_timeline(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Top 10%, top 5% and bottom 50% shares and the Gini, per quarter,
    as fractions (the ECB publishes percentages)."""
    periods: dict[date, dict[str, Any]] = {}
    for p in points:
        dims = p["dimensions"]
        row = periods.setdefault(p["time"], {"period": quarter(p["time"])})
        if dims.get("unit_measure") == "PT" and dims.get("dwa_grp") in _ECB_SHARES:
            row[_ECB_SHARES[dims["dwa_grp"]]] = round(p["value"] / 100, 4)
        elif dims.get("unit_measure") == "GI":
            row["gini"] = round(p["value"] / 100, 4)
        elif dims.get("unit_measure") == "EUR_MD":
            row["median_eur"] = round(_scaled(p), 2)
        elif dims.get("unit_measure") == "EUR_MN":
            row["mean_eur"] = round(_scaled(p), 2)
    return [periods[t] for t in sorted(periods)]


def ecb_composition(points: list[dict[str, Any]]) -> tuple[str | None, list[dict[str, Any]]]:
    """The newest quarter's balance sheet of the average household in each
    group: assets by kind, debts by kind and net wealth, in euros."""
    if not points:
        return None, []
    newest = max(p["time"] for p in points)
    rows = {g: {"group": g, "assets_eur": {}, "liabilities_eur": {}, "net_eur": None}
            for g in ECB_GROUPS}
    for p in points:
        dims = p["dimensions"]
        row = rows.get(dims.get("dwa_grp"))
        if p["time"] != newest or row is None:
            continue
        instr, value = dims.get("instr_asset"), round(_scaled(p), 2)
        if instr in ECB_ASSETS and dims.get("account_entry") == "A":
            row["assets_eur"][ECB_ASSETS[instr]] = value
        elif instr in ECB_LIABILITIES:
            row["liabilities_eur"][ECB_LIABILITIES[instr]] = abs(value)
        elif instr == "NWA":
            row["net_eur"] = value
    return quarter(newest), [r for r in rows.values() if r["assets_eur"]]


def ecb_profile(summary: list[dict[str, Any]],
                composition: list[dict[str, Any]]) -> dict[str, Any] | None:
    history = ecb_timeline(summary)
    if not history:
        return None
    period, groups = ecb_composition(composition)
    return {**history[-1], "history": history,
            "composition_period": period, "composition": groups}


# ── Reads ─────────────────────────────────────────────────────────

def _source(request: Request):
    src = getattr(request.app.state, "fontem_stats_source", None)
    if src is None or not src.configured:
        raise HTTPException(status_code=503,
                            detail="stats store unavailable (STATS_DATABASE_URL unset)")
    return src


_ECB_SUMMARY = {"instr_asset": ("NWA",), "unit_measure": ("PT", "GI", "EUR_MD", "EUR_MN")}


def _ecb_for(src, geo: str) -> dict[str, Any] | None:
    summary = src.fetch_points(ECB_DWA, geo=(geo,), dims=_ECB_SUMMARY)
    if not summary:
        return None
    newest = max(p["time"] for p in summary).year
    composition = src.fetch_points(
        ECB_DWA, geo=(geo,), since=newest,
        dims={"unit_measure": ("EUR_R_NH",), "dwa_grp": ECB_GROUPS,
              "instr_asset": ("NWA", *ECB_ASSETS, *ECB_LIABILITIES)})
    return ecb_profile(summary, composition)


def _by_geo(points: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for p in points:
        out.setdefault(p["geo"], []).append(p)
    return out


def _wid_newest(dist: list[dict[str, Any]], macro: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A country's newest WID shares and its average per adult in euros."""
    timeline = wid_timeline(dist)
    if not timeline:
        return None
    newest = timeline[-1]
    _, rate = euro_rate(macro)
    average = _wid_value(dist, newest["year"], "ahweal", "p0p100")
    return {**newest, "average_eur": None if average is None else round(average / rate, 2)}


@router.get(
    "/wealth",
    responses={503: _NO_STORE},
    openapi_extra=agent_tool(
        name="compare_wealth_concentration",
        when=("the user compares how concentrated wealth is across EU member states, "
              "or asks which country is most or least unequal in wealth"),
        group="statistics"),
)
def wealth_comparison(request: Request) -> dict[str, Any]:
    """Every member state's newest wealth shares: top 10%, top 1% and
    bottom 50% of adults with the average per adult in euros (WID.world),
    and the top 10% and bottom 50% of households with the median and the
    Gini (ECB). Each country carries its own year or quarter."""
    src = _source(request)
    since = date.today().year - 6
    dist = src.fetch_points(WID_DIST, since=since, dims={
        "series": ("shweal", "ahweal"), "percentile": ("p0p100", *WID_TIMELINE)})
    macro = src.fetch_points(WID_MACRO, dims={"series": ("inyixx", "xlceux")})
    ecb = src.fetch_points(ECB_DWA, since=since - 4, dims={
        "instr_asset": ("NWA",), "unit_measure": ("PT", "GI", "EUR_MD"),
        "dwa_grp": ("T10", "B50", "_Z")})

    dist_by, macro_by, ecb_by = _by_geo(dist), _by_geo(macro), _by_geo(ecb)
    countries = []
    for geo in sorted(set(dist_by) | set(ecb_by)):
        code = alpha3(geo)
        if code in MEMBER_STATES:
            countries.append({"code": code, "iso2": iso2(code),
                              "wid": _wid_newest(dist_by.get(geo, []), macro_by.get(geo, [])),
                              "ecb": next(reversed(ecb_timeline(ecb_by.get(geo, []))), None)})
    return {"countries": countries, "sources": SOURCES}


@router.get(
    "/{code}/wealth",
    responses={404: _NOT_FOUND, 503: _NO_STORE},
    openapi_extra=agent_tool(
        name="country_wealth",
        when=("the user asks how wealth is distributed in one EU member state: the share "
              "of the top 1% or 10%, what it takes to be in them, how many people that "
              "is, or what households at the top and bottom own"),
        group="statistics"),
)
def country_wealth(code: str, request: Request) -> dict[str, Any]:
    """One member state's wealth distribution. ``wid``: the newest year's
    groups from the bottom 50% to the top 0.001% of adults (share,
    average, entry threshold, number of adults) in euros at WID's base-year
    prices, and the shares of every year. ``ecb``: household shares, Gini,
    median and mean per quarter since 2009, and what the average household
    of each group owns and owes; null for the six members the ECB does
    not cover."""
    alpha = code.upper()
    geo = store_geo(alpha)
    if geo is None:
        raise HTTPException(status_code=404, detail="wealth data covers EU member states only")
    src = _source(request)
    dist = src.fetch_points(WID_DIST, geo=(geo,), dims={
        "series": ("shweal", "ahweal", "thweal"), "percentile": _WID_ALL})
    macro = src.fetch_points(WID_MACRO, geo=(geo,),
                             dims={"series": ("npopul", "inyixx", "xlceux")})
    wid = wid_profile(dist, macro)
    ecb = _ecb_for(src, geo)
    if wid is None and ecb is None:
        raise HTTPException(status_code=404, detail="no wealth data loaded for this country")
    return {"code": alpha, "iso2": iso2(alpha), "wid": wid, "ecb": ecb, "sources": SOURCES}
