"""
Countries API Router
====================
A country's profile and its goods trade, from the Eurostat Comext flows
``load_eu_trade`` writes: ``(:TradeFlow)-[:REPORTED_BY|WITH_PARTNER]->(:Country)``
and ``(:TradeFlow)-[:OF_PRODUCT]->(:HsCode)``, one node per reporter,
partner, HS heading, flow and year, with the twelve months on it.

Two perspectives, because the source has one. Comext is what EU member
states declare. A member state's page is its own declarations: what it
imports from and exports to every partner. Any other country — Russia,
China, the United States — declares nothing here, so its page is the
mirror: what the members say they bought from it (its exports to the EU)
and sold to it (its imports from the EU). Every response says which, so a
reader never takes "imports from the EU" for a country's total imports.

Membership, not reporting, decides the perspective: the United Kingdom
reports in the data until 2020, but its page, like any non-member's, is
the mirror. A mirror counts today's 27 members only, so leaving the EU
does not show up as a fall in a partner's trade with it. Before 1999 it is
the members of those years among them: ten until 1994, thirteen until 1998.

A question over every product reads :TradeTotal, one node per reporter,
partner, flow and year that the loader sums from the flows: Germany's
profile is some 20,000 totals over 39 years where it was 7 million flows
and eight seconds. A product filter, or rows by product, still reads the
flows.

Queries name their index. With a product filter the planner preferred the
product index (every reporter's crude oil, every year) over the country's
own: 2.7 s for Germany's fuel imports against 0.4 s with the hint. A
query of the flows for one year names the (country, year) index.
Answers change once a month, when Eurostat publishes; they are cached.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Annotated, Any, Callable, Literal

import pycountry
from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query

from src.data.graph.neo4j_client import Neo4jClient

router = APIRouter(prefix="/countries", tags=["countries"])
logger = logging.getLogger(__name__)

Flow = Literal["import", "export"]
GroupBy = Literal["partner", "product", "chapter"]

#: In the mirror, a country's imports are what members say they exported
#: to it, and the other way round.
_MIRROR = {"import": "export", "export": "import"}
#: Today's member states, alpha-3.
MEMBER_STATES = frozenset(
    "AUT BEL BGR CYP CZE DEU DNK EST ESP FIN FRA GRC HRV HUN IRL ITA LTU LUX "
    "LVA MLT NLD POL PRT ROU SWE SVN SVK".split())
_MEMBERS = sorted(MEMBER_STATES)
_CODE = re.compile(r"^[A-Z]{2,3}$")
#: A chapter ('27') or a heading ('2709', or a confidential bucket '27XX').
_PRODUCT = re.compile(r"^\d{2}(?:[\dA-Z]{2})?$", re.ASCII)
_WATERMARK = "MATCH (w:TradeWatermark {id: 'comext-products'}) RETURN w.latest_period AS p"

#: Answers move when Eurostat publishes, monthly. Six hours keeps a release
#: visible the same day without recomputing a German year per page view.
CACHE_TTL_SECONDS = 6 * 3600
#: Past its TTL an answer is still served for this long, while one
#: background thread recomputes it: a visitor does not wait on a cold Neo4j
#: page cache for an answer the pod already had (a country's ownership
#: profile reads in ~3 s warm and up to ~10 s cold).
STALE_SECONDS = 24 * 3600
_CACHE_MAX = 2048
_cache: dict[tuple, tuple[float, Any]] = {}
_cache_lock = threading.Lock()
_refreshing: set[tuple] = set()


def _store(key: tuple, at: float, value: Any) -> None:
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[key] = (at, value)


def _refresh(key: tuple, compute: Callable[[], Any]) -> None:
    """Recompute a stale answer in the background. A failure keeps the
    stale answer; the next request past the TTL tries again."""
    try:
        at = time.time()
        _store(key, at, compute())
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("countries: refreshing %s failed: %s", key, exc)
    finally:
        with _cache_lock:
            _refreshing.discard(key)


def _cached(key: tuple, compute: Callable[[], Any]) -> Any:
    """The answer for ``key``: fresh from the cache, else stale from the
    cache while one thread refreshes it, else computed now."""
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        age = now - hit[0] if hit else None
        if hit and age < CACHE_TTL_SECONDS:
            return hit[1]
        if hit and age < CACHE_TTL_SECONDS + STALE_SECONDS:
            if key not in _refreshing:
                _refreshing.add(key)
                threading.Thread(target=_refresh, args=(key, compute), daemon=True,
                                 name="countries-cache-refresh").start()
            return hit[1]
    value = compute()
    _store(key, now, value)
    return value


def iso2(code: str) -> str | None:
    """Alpha-2 for a browser to name and flag the country in any language
    (Intl.DisplayNames). Kosovo is XK; Eurostat's two-letter pseudo-partners
    (QS stores and provisions, XC Ceuta, ...) have none."""
    if code == "XKX":
        return "XK"
    if len(code) != 3:
        return None
    country = pycountry.countries.get(alpha_3=code)
    return country.alpha_2 if country else None


def months_published(year: int, latest_period: str | None) -> int:
    """How many of ``year``'s months Eurostat has published."""
    if not latest_period:
        return 0
    latest_year, latest_month = int(latest_period[:4]), int(latest_period[5:7])
    if year < latest_year:
        return 12
    return latest_month if year == latest_year else 0


def latest_full_year(latest_period: str | None) -> int | None:
    if not latest_period:
        return None
    year = int(latest_period[:4])
    return year if latest_period[5:7] == "12" else year - 1


class TradeFilter:  # pylint: disable=too-few-public-methods
    """The WHERE clause for one country's flows, in its perspective.

    A member state is matched as reporter, any other country as partner,
    and the stored flow is mirrored for the latter. ``counterpart`` is the
    property naming the other side: the partner of a reporter, or the
    reporting member state of a mirror."""

    def __init__(self, country: dict[str, Any], flow: Flow | None = None, *,
                 year: int | None = None, counterpart: str | None = None,
                 product: str | None = None):
        code, reporter = country["code"], country["reporter"]
        self.reporter = reporter
        side, other = ("reporter", "partner") if reporter else ("partner", "reporter")
        self.side, self.year, self.product = side, year, product
        self.counterpart = f"f.{other}"
        conds = [f"f.{side} = $code"]
        self.params: dict[str, Any] = {"code": code}
        if not reporter:
            conds.append("f.reporter IN $members")
            self.params["members"] = _MEMBERS
        if flow is not None:
            conds.append("f.flow = $flow")
            self.params["flow"] = flow if reporter else _MIRROR[flow]
        if year is not None:
            conds.append("f.year = $year")
            self.params["year"] = year
        if counterpart:
            conds.append(f"{self.counterpart} = $counterpart")
            self.params["counterpart"] = counterpart
        if product:
            conds.append("f.product STARTS WITH $product")
            self.params["product"] = product
        self.where = " AND ".join(conds)

    def match(self, by: GroupBy | None = None) -> str:
        """The MATCH with its index: the totals, unless the question
        filters on a product or wants rows by product."""
        if self.product is None and by in (None, "partner"):
            return f"MATCH (f:TradeTotal) USING INDEX f:TradeTotal({self.side})"
        index = self.side if self.year is None else f"{self.side}, year"
        return f"MATCH (f:TradeFlow) USING INDEX f:TradeFlow({index})"

    def flow_of(self, stored: str) -> str:
        """A stored flow in this country's terms."""
        return stored if self.reporter else _MIRROR[stored]

    def group_key(self, by: GroupBy) -> str:
        return {"partner": self.counterpart, "product": "f.product",
                "chapter": "substring(f.product, 0, 2)"}[by]


def _month_sums(prop: str, alias: str) -> str:
    return ", ".join(f"sum(f.{prop}[{i}]) AS {alias}{i}" for i in range(12))


def grouped_query(flt: TradeFilter, by: GroupBy) -> str:
    """Totals per counterpart / heading / chapter, with the twelve monthly
    value sums: twelve aggregates rather than collecting every array."""
    months = ", ".join(f"v{i}" for i in range(12))
    return (
        f"{flt.match(by)} WHERE {flt.where} "
        f"WITH {flt.group_key(by)} AS k, sum(f.value_eur) AS v, "
        f"sum(f.quantity_kg) AS q, {_month_sums('monthly_value_eur', 'v')} "
        f"RETURN k, v, q, [{months}] AS months ORDER BY v DESC"
    )


def series_query(flt: TradeFilter) -> str:
    """Per-year monthly sums of value and quantity, for a timeline."""
    vals = ", ".join(f"v{i}" for i in range(12))
    qtys = ", ".join(f"q{i}" for i in range(12))
    return (
        f"{flt.match()} WHERE {flt.where} "
        f"WITH f.year AS y, {_month_sums('monthly_value_eur', 'v')}, "
        f"{_month_sums('monthly_quantity_kg', 'q')} "
        f"RETURN y, [{vals}] AS v, [{qtys}] AS q ORDER BY y"
    )


def shape_rows(rows: list[dict], prev: dict[str, list[float]], labels: dict[str, str | None],
               months: int, limit: int) -> dict[str, Any]:
    """Rows as the page lists them: share of the total, the same months of
    the year before (so a partial year is compared like for like), and the
    published months only."""
    total_v = sum(r["v"] or 0 for r in rows)
    total_q = sum(r["q"] or 0 for r in rows)

    def ytd(series: list[float] | None) -> float:
        return round(sum((series or [])[:months]), 2)

    out = []
    for r in rows[:limit]:
        value = r["v"] or 0
        out.append({
            "code": r["k"], "label": labels.get(r["k"]),
            "value_eur": round(value, 2), "quantity_kg": r["q"] or 0,
            "share": round(value / total_v, 6) if total_v else 0.0,
            "prev_value_eur": ytd(prev[r["k"]]) if r["k"] in prev else None,
            "monthly_value_eur": [round(v or 0, 2) for v in r["months"][:months]],
        })
    return {
        "total": {"value_eur": round(total_v, 2), "quantity_kg": total_q,
                  "prev_value_eur": round(sum(ytd(p) for p in prev.values()), 2)},
        "rows": out, "row_count": len(rows),
    }


def shape_series(rows: list[dict], latest_period: str | None) -> list[dict[str, Any]]:
    """Per-year arrays as one monthly timeline, cut at the newest month."""
    out = []
    for r in rows:
        for i in range(months_published(r["y"], latest_period)):
            out.append({"period": f"{r['y']}-{i + 1:02d}",
                        "value_eur": round(r["v"][i] or 0, 2),
                        "quantity_kg": r["q"][i] or 0})
    return out


def _country(session, code: str) -> dict[str, Any] | None:
    record = session.run(
        "MATCH (c:Country {code: $code}) "
        "RETURN c.code AS code, c.label AS label, c.description AS description, "
        "c.code IN $members AS reporter, "
        "[(c)-[:HAS_NUTS_REGION]->(n:Nuts) | {code: n.code, label: n.label}][0] AS nuts",
        code=code, members=_MEMBERS).single()
    return dict(record) if record else None


def _latest_period(session) -> str | None:
    record = session.run(_WATERMARK).single()
    return record["p"] if record else None


def _labels(session, by: GroupBy, codes: list[str]) -> dict[str, str | None]:
    label = "Country" if by == "partner" else "HsCode"
    return {r["code"]: r["label"] for r in session.run(
        f"MATCH (n:{label}) WHERE n.code IN $codes RETURN n.code AS code, n.label AS label",
        codes=codes)}


def _normalise(code: str) -> str:
    code = code.upper()
    if not _CODE.match(code):
        raise HTTPException(status_code=422, detail="country code must be ISO alpha-3")
    return code


def _resolve(session, code: str) -> dict[str, Any]:
    country = _country(session, code)
    if country is None:
        raise HTTPException(status_code=404, detail="country not found")
    return country


@router.get("")
@inject
def list_countries(*, neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """Every country and territory the trade data names, members first."""
    def compute():
        with neo4j.session() as session:
            rows = session.run(
                "MATCH (c:Country) RETURN c.code AS code, c.label AS label, "
                "c.code IN $members AS reporter "
                "ORDER BY c.label", members=_MEMBERS).data()
        return {"countries": [{**r, "iso2": iso2(r["code"])} for r in rows]}
    return _cached(("list",), compute)


_NOT_FOUND = {"description": "no such country"}
_BAD_CODE = {"description": "the country code is not alpha-3, or the product "
                            "is not an HS chapter or heading"}


@router.get("/{code}", responses={404: _NOT_FOUND, 422: _BAD_CODE})
@inject
def country_profile(code: str, *, neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """Who the country is in the graph, and its trade per year in both
    directions, in its own perspective (reporter or mirror)."""
    code = _normalise(code)

    def compute():
        with neo4j.session() as session:
            country = _resolve(session, code)
            latest = _latest_period(session)
            flt = TradeFilter(country)
            rows = session.run(
                f"{flt.match()} WHERE {flt.where} "
                "RETURN f.year AS y, f.flow AS fl, sum(f.value_eur) AS v, "
                "sum(f.quantity_kg) AS q ORDER BY y", **flt.params).data()
        years: dict[int, dict[str, Any]] = {}
        for r in rows:
            entry = years.setdefault(r["y"], {"year": r["y"],
                                              "months": months_published(r["y"], latest)})
            flow = flt.flow_of(r["fl"])
            entry[f"{flow}s_eur"] = round(r["v"] or 0, 2)
            entry[f"{flow}s_kg"] = r["q"] or 0
        return {
            **country, "iso2": iso2(code),
            "perspective": "reporter" if country["reporter"] else "partner",
            "latest_period": latest, "latest_full_year": latest_full_year(latest),
            "years": [years[y] for y in sorted(years)],
        }
    return _cached(("profile", code), compute)


@router.get("/{code}/trade", responses={404: _NOT_FOUND, 422: _BAD_CODE})
@inject
def country_trade(  # pylint: disable=too-many-arguments
    code: str,
    *,
    flow: Annotated[Flow, Query(description="The country's imports or exports")],
    year: Annotated[int | None, Query(ge=1988, le=2100,
                                      description="Default: the latest full year")] = None,
    by: Annotated[GroupBy, Query(description="Group rows by counterpart, "
                                             "HS heading or HS chapter")] = "partner",
    product: Annotated[str | None, Query(description="HS chapter (27) or heading (2709)")] = None,
    partner: Annotated[str | None, Query(description="Counterpart country, alpha-3")] = None,
    limit: Annotated[int, Query(ge=1, le=2000)] = 100,
    neo4j: FromDishka[Neo4jClient],
) -> dict[str, Any]:
    """One year of the country's imports or exports, grouped, with the same
    months of the year before for comparison."""
    code = _normalise(code)
    if product is not None and not _PRODUCT.match(product.upper()):
        raise HTTPException(status_code=422, detail="product must be an HS chapter or heading")
    product = product.upper() if product else None
    partner = _normalise(partner) if partner else None

    def compute():
        with neo4j.session() as session:
            country = _resolve(session, code)
            latest = _latest_period(session)
            the_year = year or latest_full_year(latest)
            if the_year is None:
                raise HTTPException(status_code=404, detail="no trade data loaded")
            months = months_published(the_year, latest)
            flt = TradeFilter(country, flow, year=the_year,
                              counterpart=partner, product=product)
            rows = session.run(grouped_query(flt, by), **flt.params).data()
            prev_flt = TradeFilter(country, flow, year=the_year - 1,
                                   counterpart=partner, product=product)
            prev = {r["k"]: r["months"] for r in
                    session.run(grouped_query(prev_flt, by), **prev_flt.params).data()}
            labels = _labels(session, by, [r["k"] for r in rows[:limit]])
        shaped = shape_rows(rows, prev, labels, months, limit)
        if by == "partner":
            for row in shaped["rows"]:
                row["iso2"] = iso2(row["code"])
        return {
            "country": code, "perspective": "reporter" if country["reporter"] else "partner",
            "flow": flow, "year": the_year, "by": by, "months": months,
            "filters": {"product": product, "partner": partner}, **shaped,
        }
    return _cached(("trade", code, flow, year, by, product, partner, limit), compute)


@router.get("/{code}/trade/series", responses={404: _NOT_FOUND, 422: _BAD_CODE})
@inject
def country_trade_series(
    code: str,
    flow: Annotated[Flow, Query()],
    product: Annotated[str | None, Query(description="HS chapter (27) or heading (2709)")] = None,
    partner: Annotated[str | None, Query(description="Counterpart country, alpha-3")] = None,
    *,
    neo4j: FromDishka[Neo4jClient],
) -> dict[str, Any]:
    """Month by month across every loaded year, for a timeline."""
    code = _normalise(code)
    if product is not None and not _PRODUCT.match(product.upper()):
        raise HTTPException(status_code=422, detail="product must be an HS chapter or heading")
    product = product.upper() if product else None
    partner = _normalise(partner) if partner else None

    def compute():
        with neo4j.session() as session:
            country = _resolve(session, code)
            latest = _latest_period(session)
            flt = TradeFilter(country, flow, counterpart=partner, product=product)
            rows = session.run(series_query(flt), **flt.params).data()
        return {"country": code, "flow": flow,
                "perspective": "reporter" if country["reporter"] else "partner",
                "filters": {"product": product, "partner": partner},
                "series": shape_series(rows, latest)}
    return _cached(("series", code, flow, product, partner), compute)
