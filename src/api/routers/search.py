"""The search page's endpoint: one list from every store, best first.

``GET /search/results`` asks src/search and completes the page: a petition's
and a lobbyist's summary in the reader's language, the contracts a company won
or a public body awarded, where a Parliament record opens. ``GET
/search/health`` says when the nightly job behind those figures last ran.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated, Any

import psycopg
import pycountry
from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, Query, Response

from src.analysis.contract_data_source import ContractDataSource
from src.api.lang import safe_lang
from src.api.parliament_texts import procedure_url
from src.data.sitemap_lists import dsn as ranks_dsn
from src.search.model import Filters
from src.search.near import near_region
from src.search.service import Asked, SearchService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/search", tags=["search"])

_COUNTRY = re.compile(r"^[A-Z]{3}$")
_ISO2_TO_ISO3: dict[str, str] = {c.alpha_2: c.alpha_3 for c in pycountry.countries}


def _nuts_country_iso3(nuts: str | None) -> str | None:
    """The alpha-3 of ``nuts`` when it is a whole country ("PT"): records
    coded with the country alone carry that. None for a deeper code."""
    return _ISO2_TO_ISO3.get(nuts) if nuts is not None and len(nuts) == 2 else None


#: Result types whose card shows the contracts it won (a company) or
#: awarded (a public body), and their value: search.entity_figures, which
#: the nightly rank job's figures step writes, counted as each page counts them.
_FIGURE_TYPES = ("company", "authority")


#: Register entries whose card reads its texts from the graph, and the
#: bucket of get_register_cards their id is looked up in. Their index row is
#: the original — a petition's English title and objectives in full, a
#: registrant's name and the register's tag (``eu-lobbying``) — so the card
#: takes its title and a tweet-long summary in the reader's language from
#: the node instead.
_REGISTER_CARDS = {"petition": "petitions", "eu_lobbying": "lobbyists"}


def _register_cards(results: list[dict], lang: str | None,
                    source: ContractDataSource) -> None:
    """Petition and lobbying cards in the reader's language, in place.

    A card with a summary shows it as its subtitle (``subtitle_is_summary``,
    machine-written) and drops the rest of the indexed text; a lobbying card
    without one drops the register's tag. A petition's title is its
    official version in ``lang`` where the register publishes one, the
    published one kept as ``title_original``. Without ``lang`` the summaries
    come in their own language. A failure here costs the texts, never the
    results.
    """
    wanted: dict[str, list[str]] = {"petitions": [], "lobbyists": []}
    for r in results:
        if r["type"] in _REGISTER_CARDS:
            wanted[_REGISTER_CARDS[r["type"]]].append(r["id"])
    if not any(wanted.values()):
        return
    try:
        found = source.get_register_cards(lang, petition_ids=wanted["petitions"],
                                          lobbyist_ids=wanted["lobbyists"])
    except Exception:  # pylint: disable=broad-except
        logger.warning("search: register texts unavailable (lang=%s)", lang, exc_info=True)
        return
    for r in results:
        card = found.get(_REGISTER_CARDS.get(r["type"], ""), {}).get(r["id"])
        if card is None:
            continue
        if card.get("title") and card["title"] != r["title"]:
            r["title_original"], r["title"] = r["title"], card["title"]
        if card.get("summary"):
            r.update(subtitle=card["summary"], context="", subtitle_is_summary=True)
        elif r["type"] == "eu_lobbying":
            r.update(subtitle="", context="")


@dataclass
class SearchFilters:  # pylint: disable=too-many-instance-attributes
    """The facet filters and the reader's region, as query parameters."""
    country: Annotated[str | None, Query(max_length=3)] = None
    # NUTS region prefix cascade (PT18 matches PT18X/PT18Y at NUTS3
    # depth); sector = coarse taxonomy (CPV top-2 for contracts,
    # authority_type for authorities, etc.).
    nuts: Annotated[str | None, Query(max_length=8, pattern=r"^[A-Z]{2}[A-Z0-9]{0,6}$")] = None
    sector: Annotated[str | None, Query(max_length=8)] = None
    # The reader's region (a 2024 NUTS code of any level, usually the
    # estimate /geo/client-region gives): results there rank higher, nothing
    # is filtered out. Sent by the page rather than read from the request
    # here, so a cached response is never someone else's region.
    near: Annotated[str | None, Query(max_length=5, pattern=r"^[A-Z]{2}[A-Z0-9]{0,3}$")] = None
    date_from: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None
    date_to: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None


@router.get("/results")
@inject
# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def search_results(
    q: Annotated[str, Query(min_length=1, max_length=200)],
    filters: Annotated[SearchFilters, Depends()],
    types: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    lang: Annotated[str | None, Query(max_length=8)] = None,
    *,
    contracts: FromDishka[ContractDataSource],
    stores: FromDishka[SearchService],
) -> dict[str, Any]:
    """Search everything the platform holds, in every language it holds it in.

    Returns ``{query, results, counts, has_more, partial, timing_ms, mode}``,
    each result with a ``score`` on one scale. ``counts`` is per type, over
    every match up to 10,000. ``partial`` names the kinds whose store did not
    answer in time, which are missing from the results.
    """
    return _page(_asked(q, types, filters, lang, (limit, offset)), stores, contracts)


def _asked(q: str, types: str | None, f: SearchFilters, lang: str | None,
           page: tuple[int, int]) -> Asked:
    """The request as the engines take it. A country that is not a code
    matches nothing."""
    country = f.country.upper() if f.country else None
    return Asked(
        query=q, types=tuple(t.strip() for t in (types or "").split(",") if t.strip()) or None,
        filters=Filters(
            country=country if country is None or _COUNTRY.match(country) else "none",
            nuts=f.nuts, nuts_country=_nuts_country_iso3(f.nuts), sector=f.sector,
            date_from=f.date_from, date_to=f.date_to),
        near=near_region(f.near), near_code=f.near, lang=safe_lang(lang),
        limit=page[0], offset=page[1])


def _page(asked: Asked, stores: SearchService, contracts: ContractDataSource) -> dict:
    """The page ``asked`` for, from the stores themselves."""
    answer = stores.search(asked)
    end = asked.offset + asked.limit
    # Copies: the answer is kept for the next page, and the cards below are
    # completed in place.
    results = [dict(r) for r in answer.results[asked.offset:end]]
    for result in results:
        # The one kind of result with no page here.
        if result["type"] == "procedure":
            result["meta"] = {**result["meta"], "url": procedure_url(
                result["meta"]["label"], asked.lang)}
    _attach_figures(results)
    _register_cards(results, asked.lang, contracts)
    return {
        "query": asked.query, "results": results, "counts": answer.counts,
        "has_more": len(answer.results) > end, "partial": answer.partial,
        "timing_ms": answer.timing_ms,
        # For a page loaded before the old search went, which asks which it is.
        "mode": "stores", "ranked": True,
    }


def _attach_figures(results: list[dict]) -> None:
    """The contracts each company won or public body awarded, where the rank
    job has counted them. Cards are whole without them."""
    dsn = ranks_dsn()
    wanted = {(r["type"], r["id"]): r for r in results if r["type"] in _FIGURE_TYPES}
    if not dsn or not wanted:
        return
    types, ids = zip(*wanted)
    try:
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            conn.read_only = True
            conn.execute("SET statement_timeout = 1000")
            rows = conn.execute(
                "SELECT entity_type, entity_id, contracts, value_eur FROM search.entity_figures"
                " WHERE entity_type = ANY(%(types)s) AND entity_id = ANY(%(ids)s)",
                {"types": sorted(set(types)), "ids": list(ids)},
            ).fetchall()
    except psycopg.Error:
        logger.warning("search: contract figures unavailable", exc_info=True)
        return
    for entity_type, entity_id, contracts, value_eur in rows:
        if card := wanted.get((entity_type, entity_id)):
            card["figures"] = {"contracts": int(contracts), "value_eur": float(value_eur)}


@router.get("/health")
def search_health(response: Response) -> dict[str, Any]:
    """When the nightly rank job last ran, for the monitor and the e2e gate.

    ``ranks_age_hours``: hours since it ranked the entities; the Uptime Kuma
    monitor alerts past 30. ``steps``: what each of its steps last did (ranks,
    figures, country_contracts, sitemaps). Always a 200 with whatever is
    known; a missing store, table or run shows as nulls, which the monitor
    reads as stale. The search itself does not depend on any of it.
    """
    response.headers["Cache-Control"] = "no-store"
    out: dict[str, Any] = {"ranks_computed_at": None, "ranks_age_hours": None, "steps": {}}
    dsn = ranks_dsn()
    if not dsn:
        return {**out, "error": "rank store not configured"}
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.read_only = True
            conn.execute("SET statement_timeout = 2000")
            out["steps"] = dict(conn.execute("SELECT key, value FROM search.job_state").fetchall())
    except psycopg.Error:
        return {**out, "error": "rank state unavailable"}
    if computed_at := (out["steps"].get("ranks") or {}).get("computed_at"):
        age = datetime.now(timezone.utc) - datetime.fromisoformat(computed_at)
        out["ranks_computed_at"] = computed_at
        out["ranks_age_hours"] = round(age.total_seconds() / 3600, 2)
    return out
