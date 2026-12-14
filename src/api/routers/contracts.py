"""
Contracts API Router
=====================
Endpoints for procurement data — company contracts, authority contracts,
contract detail, sector summary, and unified search.
"""
from __future__ import annotations

import os
import re
import time
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Literal

import httpx
from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from src.analysis.contract_data_source import ContractDataSource
from src.data.graph._value_quality import canonical_count
from src.analysis.person_data_source import PersonDataSource
from src.api import graph_schema
from src.api.lang import authority_name_expr, safe_lang
from src.api.listed_companies import ListedCompanies
from src.api.parliament_texts import title_of
from src.api.ttl_cache import KeyedStore
from src.data.graph.authority_ensemble import company_side
from src.data.graph.graph_parliament_source import GraphParliamentSource
from src.data.graph.identity import authority_twin
from src.data.graph.wikidata_link import linked_qid
from src.data.graph.neo4j_client import Neo4jClient
from src.services.ted_lookup import (
    TedLookupError,
    detail_url_for,
    resolve_publication_number,
)


from src.api.agent_tools import agent_tool

router = APIRouter(tags=["contracts"])

#: Orderings a contract list accepts. Declared as a Literal so FastAPI
#: rejects anything else at the edge and OpenAPI (and the agent tool
#: description) lists the four by name.
ContractSort = Literal["recent", "oldest", "value_desc", "value_asc"]

_SORT_DOC = (
    "Ordering: `recent` (default, newest award date first), `oldest`, "
    "`value_desc` (largest contract value first) or `value_asc`. "
    "Contracts with no date, or no value, sort last in every order. "
    "Applied before `limit`, so the page is the top N of the whole "
    "list rather than an arbitrary slice sorted afterwards."
)


@router.get(
    "/companies/{gmr_id}/contracts",
    openapi_extra=agent_tool(
        name="company_contracts",
        when="the user asks what a specific company won, after you have its id",
        params=("limit", "sort"),
        group="contracts"),
)
@inject
def company_contracts(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    gmr_id: str,
    years: int = Query(5, ge=1, le=20),
    limit: int = Query(50, ge=1, le=200),
    lang: str | None = Query(None),
    sort: Annotated[ContractSort, Query(description=_SORT_DOC)] = "recent",
    *,
    source: FromDishka[ContractDataSource],
):
    """Contracts awarded to a company. `lang` (ISO-639-1) swaps in the
    translated Authority name when available, falls back to the stored
    original."""
    return source.get_company_contracts(
        gmr_id, years=years, limit=limit, lang=safe_lang(lang), sort=sort,
    )


@router.get(
    "/companies/{gmr_id}/cohesion-grants",
    openapi_extra=agent_tool(
        name="company_cohesion_grants",
        when="the user asks about EU cohesion or structural funding a company received",
        group="contracts"),
)
@inject
def company_cohesion_grants(
    gmr_id: str,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    lang: Annotated[str | None, Query()] = None,
    *,
    source: FromDishka[ContractDataSource],
):
    """EU cohesion (Kohesio) grants attained by a company — amount, fund,
    programme, dates — mirroring the contracts panel on the funding side.
    Titles in `lang` where translated, with `title_original` beside them."""
    return source.get_company_cohesion_grants(gmr_id, limit=limit, lang=safe_lang(lang))


@router.get(
    "/cohesion-grants/{disclosure_id}",
    responses={404: {"description": "no eu-cohesion grant with that disclosure_id"}},
)
@inject
def cohesion_grant_detail(
    disclosure_id: str,
    lang: Annotated[str | None, Query()] = None,
    *,
    source: FromDishka[ContractDataSource],
):
    """One EU cohesion (Kohesio) grant, keyed by the `disclosure_id` the
    company grant rows carry: title in `lang` where translated (with
    `title_original` beside it), description, EU contribution and total
    budget, fund, programme, dates, NUTS code, country, Kohesio link, and
    the named beneficiaries as `[{gmr_id, name, country}]`."""
    result = source.get_cohesion_grant(disclosure_id, lang=safe_lang(lang))
    if result is None:
        raise HTTPException(status_code=404, detail="Cohesion grant not found")
    return result


#: Per list, per request. A briefing page holds a few hundred items at most.
MAX_TRANSLATION_KEYS = 500


class TitleTranslationsRequest(BaseModel):
    """Which titles to translate. ``lang`` outside the 24 EU codes gives an
    empty answer rather than an error: the caller simply keeps its text."""

    lang: str
    contract_keys: list[str] = Field(default_factory=list, max_length=MAX_TRANSLATION_KEYS)
    notice_ids: list[str] = Field(default_factory=list, max_length=MAX_TRANSLATION_KEYS)
    cohesion_ids: list[str] = Field(default_factory=list, max_length=MAX_TRANSLATION_KEYS)
    authority_ids: list[str] = Field(default_factory=list, max_length=MAX_TRANSLATION_KEYS)
    #: Contract keys whose buyer name a briefing card shows.
    buyer_contract_keys: list[str] = Field(default_factory=list, max_length=MAX_TRANSLATION_KEYS)
    #: Transparency Register ids whose goals summary a briefing card shows.
    lobbyist_ids: list[str] = Field(default_factory=list, max_length=MAX_TRANSLATION_KEYS)
    #: The European Parliament's debates (src/api/routers/parliament.py).
    debate_ids: list[str] = Field(default_factory=list, max_length=MAX_TRANSLATION_KEYS)


@router.post("/translations/titles")
@inject
def title_translations(
    body: TitleTranslationsRequest,
    *,
    source: FromDishka[ContractDataSource],
    parliament: FromDishka[GraphParliamentSource],
):
    """Translated titles of contracts and cohesion grants, by key.

    For the surfaces that keep their own copy of a title — briefing items
    (fontem-community-api), which read it when the item is shown. Read-only.
    Each value is ``{"title": translation, "original": stored title}``; a key
    without a translation in ``lang`` is absent, and the caller keeps its text.
    ``lobbyists`` is what each registrant named works for: ``{"summary",
    "summary_lang"}``, the tweet-long summary of its goals in ``lang`` or in
    the goals' own language (src/api/register_texts), absent without one.
    ``debates`` are titles the Parliament itself publishes, without the
    agenda number the stored ones have: ``{"title"}``, in English where it
    has none in ``lang``.
    """
    lang = safe_lang(body.lang)
    if lang is None:
        return {"lang": None, "contracts": {}, "notices": {}, "cohesion": {}, "authorities": {},
                "buyers": {}, "lobbyists": {}, "debates": {}}
    lobbyists = source.get_register_cards(lang, lobbyist_ids=body.lobbyist_ids)["lobbyists"] \
        if body.lobbyist_ids else {}
    debates = parliament.debate_titles(body.debate_ids) if body.debate_ids else {}
    return {"lang": lang, **source.get_title_translations(
        lang, contract_keys=body.contract_keys, notice_ids=body.notice_ids,
        cohesion_ids=body.cohesion_ids, authority_ids=body.authority_ids,
        buyer_contract_keys=body.buyer_contract_keys,
    ), "lobbyists": {key: card for key, card in lobbyists.items() if card.get("summary")},
        "debates": {key: {"title": title_of(debate, lang)} for key, debate in debates.items()}}


@router.get("/companies/{gmr_id}")
@inject
def company_profile(
    gmr_id: str,
    lang: str | None = Query(None),
    *,
    source: FromDishka[ContractDataSource],
    person_source: FromDishka[PersonDataSource],
    neo4j: FromDishka[Neo4jClient],
):
    """Company profile with procurement summary, directors, and group."""
    contracts = source.get_company_contracts(
        gmr_id, years=5, limit=5, lang=safe_lang(lang),
    )
    directors = person_source.get_company_directors(gmr_id)

    # Corporate group (via SUBSIDIARY_OF)
    group = None
    with neo4j.session() as session:
        group_data = session.run(
            "MATCH (member:Company {gmr_id: $gid}) "
            "OPTIONAL MATCH (member)-[:SUBSIDIARY_OF*1..5]->(ancestor) "
            "WHERE NOT EXISTS { (ancestor)-[:SUBSIDIARY_OF]->() } "
            "WITH COALESCE(ancestor, member) AS root "
            "MATCH (root)<-[:SUBSIDIARY_OF*0..5]-(child) "
            "OPTIONAL MATCH (ct:Contract)-[:AWARDED_TO]->(child) "
            "RETURN root.gmr_id AS root_id, root.name AS root_name, "
            "  root.country AS root_country, "
            "  child.gmr_id AS child_id, child.name AS child_name, "
            "  child.country AS child_country, "
            f"  {canonical_count('ct')} AS contracts "
            "ORDER BY contracts DESC",
            gid=gmr_id,
        ).data()
        wikidata_qid = linked_qid(session, "Company", gmr_id)
        twin_authority_id = authority_twin(session, gmr_id)
        if group_data and len(group_data) > 1:
            group = {
                "root_name": group_data[0]["root_name"],
                "root_country": group_data[0]["root_country"],
                "root_id": group_data[0]["root_id"],
                "entity_count": len(group_data),
                "members": [
                    {
                        "gmr_id": r["child_id"],
                        "name": r["child_name"],
                        "country": r["child_country"],
                        "contracts": r["contracts"],
                    }
                    for r in group_data
                ],
            }

    return {
        "gmr_id": gmr_id,
        "company_name": contracts.get("company_name"),
        "country": contracts.get("country"),
        "contract_count": contracts.get("contract_count", 0),
        "total_contract_value_eur": contracts.get(
            "total_contract_value_eur", 0
        ),
        "recent_contracts": contracts.get("contracts", [])[:5],
        "directors": directors,
        "group": group,
        # The Wikidata item this company is; facts at /wikidata/{qid}.
        "wikidata_qid": wikidata_qid,
        # Set when this record is one public body with an :Authority
        # (SAME_AS across the labels): the class is an authority, and its
        # page is /authority/<authority_id> (fontem/gitops#765).
        "authority_id": twin_authority_id,
    }


@router.get(
    "/authorities/{authority_id}/contracts",
    openapi_extra=agent_tool(
        name="authority_contracts",
        when="the user asks what a public buyer purchased, after you have its id",
        params=("limit", "sort"),
        group="contracts"),
)
@inject
def authority_contracts(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    authority_id: str,
    years: int = Query(5, ge=1, le=20),
    limit: int = Query(50, ge=1, le=200),
    lang: str | None = Query(None),
    sort: Annotated[ContractSort, Query(description=_SORT_DOC)] = "recent",
    *,
    source: FromDishka[ContractDataSource],
):
    """Contracts issued by an authority."""
    return source.get_authority_contracts(
        authority_id, years=years, limit=limit, lang=safe_lang(lang), sort=sort,
    )


@router.get("/authorities/{authority_id}")
@inject
def authority_profile(
    authority_id: str,
    lang: str | None = Query(None),
    *,
    source: FromDishka[ContractDataSource],
    neo4j: FromDishka[Neo4jClient],
):
    """Authority profile with spending summary, and, for a body that is
    also a company, ``as_company``: its company records, the contracts
    they won (count and value, each contract once), Recovery Fund
    receipts, listings, owners and holdings. Null for other authorities."""
    contracts = source.get_authority_contracts(
        authority_id, years=5, limit=5, lang=safe_lang(lang),
    )
    with neo4j.session() as session:
        wikidata_qid = linked_qid(session, "Authority", authority_id)
        as_company = company_side(session, authority_id)
        if wikidata_qid is None and as_company:
            # The item may be linked from the company record only (a
            # register number is what links it, and TED carries none).
            wikidata_qid = linked_qid(session, "Company", as_company["gmr_id"])
    return {
        "authority_id": authority_id,
        "authority_name": contracts.get("authority_name"),
        "authority_name_original": contracts.get("authority_name_original"),
        "country": contracts.get("country"),
        "contract_count": contracts.get("contract_count", 0),
        "total_spend_eur": contracts.get("total_spend_eur", 0),
        "recent_contracts": contracts.get("contracts", [])[:5],
        # The Wikidata item this authority is; facts at /wikidata/{qid}.
        "wikidata_qid": wikidata_qid,
        # Set when the authority is one body with :Company records (SAME_AS
        # across the labels, fontem/gitops#765): what it did as a company,
        # contracts won first. The company page redirects here, so this is
        # the only page that shows a mainly-supplier body's wins.
        "as_company": as_company,
    }


@router.get(
    "/contracts/sectors",
    openapi_extra=agent_tool(
        name="contract_sectors",
        when="the user asks which sectors or categories public money went to",
        group="contracts"),
)
@inject
def sector_summary(
    country: str | None = Query(None),
    year: int | None = Query(None),
    *,
    source: FromDishka[ContractDataSource],
):
    """Aggregated contract values by CPV sector."""
    return source.get_sector_summary(country=country, year=year)


@router.get(
    "/contracts/single-bidder-rate",
    openapi_extra=agent_tool(
        name="single_bidder_rate",
        when="the user asks about competition, uncontested tenders or procurement red flags",
        group="contracts"),
)
@inject
def single_bidder_rate(
    country: Annotated[str | None, Query()] = None,
    cpv: Annotated[str | None, Query()] = None,
    *,
    source: FromDishka[ContractDataSource],
):
    """Single-bidder rate (EC Single Market Scoreboard headline) over
    contracts with a known bidder count, optionally scoped by authority
    country and/or CPV prefix."""
    return source.get_single_bidder_stats(country=country, cpv=cpv)


@router.get(
    "/contracts/single-bidder-by-country",
    openapi_extra=agent_tool(
        name="single_bidder_by_country",
        when="the user compares competition levels between countries",
        group="contracts"),
)
@inject
def single_bidder_by_country(
    min_sample: Annotated[int, Query(ge=1)] = 20,
    limit: Annotated[int, Query(ge=1, le=200)] = 40,
    *,
    source: FromDishka[ContractDataSource],
):
    """Single-bidder rate per authority country (>= min_sample contracts),
    highest first — the cross-country benchmark."""
    return source.get_single_bidder_by_country(min_sample=min_sample, limit=limit)


#: The figures strip's answers, per (window, language, day): a day's
#: totals only grow as the sink catches up, and a quarter of an hour
#: behind is still today's news.
_DAILY_CACHE = KeyedStore(maxsize=256)
_DAILY_CACHE_SECONDS = 900


@router.get("/contracts/daily")
@inject
def daily_figures(
    response: Response,
    days: Annotated[int, Query(ge=1, le=14)] = 7,
    lang: Annotated[str | None, Query()] = None,
    *,
    source: FromDishka[ContractDataSource],
):
    """Contracts published per day over the last ``days`` days (UTC,
    today included), newest first, and the newest day's biggest contract.

    For the home page's figures strip: how many contracts, how much, from
    how many countries, and the largest one. Counted once per contract and
    summed over trusted values, like every other total on the site. A day
    with no publication (TED has none at weekends) is left out rather than
    shown as zero.
    """
    until = datetime.now(timezone.utc).date() + timedelta(days=1)
    since = until - timedelta(days=days)
    language = safe_lang(lang)
    key = (since.isoformat(), until.isoformat(), language)

    def compute():
        return source.get_daily_figures(since.isoformat(), until.isoformat(), lang=language)

    found = _DAILY_CACHE.get_or_compute(key, _DAILY_CACHE_SECONDS, compute)
    response.headers["Cache-Control"] = "public, max-age=300"
    return found


@router.get("/contracts/{notice_id}")
@inject
def contract_detail(
    notice_id: str,
    lang: str | None = Query(None),
    *,
    source: FromDishka[ContractDataSource],
):
    """Full detail for a single contract.

    Beyond the award itself the response carries ``framework``, which is
    null unless the contract either belongs to a framework procedure
    (``integrity.is_framework``) or publishes the eForms OPT-100 grouping
    key. When present it holds ``framework_id`` (the normalised key),
    ``ted_url`` (only for the publication-number form of the key — TED
    has no page for the notice-UUID form, so it is null there), the four
    term fields the notice published, and up to ten ``siblings``: the
    other award notices carrying the same key, newest first, with
    ``sibling_count`` for the whole cluster.

    What the block does NOT say: which end of the framework this is. The
    key is identical on the establishing award notice and on every
    call-off, ``is_framework`` is on both, and ~80% of the time the key
    names a call for competition this platform does not ingest. A reader
    may say "part of a framework agreement" and nothing stronger, and
    ``max_value_eur`` is the procedure's capacity, never money paid.
    """
    result = source.get_contract_detail(notice_id, lang=safe_lang(lang))
    if result is None:
        raise HTTPException(status_code=404, detail="Contract not found")
    return result


@router.get(
    "/contracts/{notice_id}/ted-link",
    responses={
        302: {"description": "redirect to the canonical TED detail URL"},
        404: {"description": "TED has no published notice for this UUID"},
        502: {"description": "TED search API unavailable or errored"},
    },
)
@inject
def contract_ted_link(
    notice_id: str,
    source: FromDishka[ContractDataSource],
) -> RedirectResponse:
    """302 to the canonical TED notice detail page for ``notice_id``.

    Two paths to a publication-number:

    1. **Stored on the Contract row** — the TED ETL resolves
       publication-numbers via TED's v3 search API at ingest time and
       persists them as ``ted_publication_number`` on the Contract
       node. When present, the redirect is O(1): one Neo4j read, no
       TED traffic, cold-pod-friendly.
    2. **Looked up live** — for contracts ingested before the ETL
       captured the field, or whose publication-number wasn't yet
       assigned at ingest (queued / not-yet-published), fall back to
       the live TED v3 search call. LRU-cached process-locally so
       repeat clicks are still O(1).

    Errors:
    - ``404`` — TED has no record of the UUID (notice never published
      or never existed). Surfaced from the lookup so the message
      doesn't drift between the ETL and the runtime path.
    - ``502`` — TED search transport error (DNS, timeout, 5xx).
      Distinct from 404 so clients can retry the rare "TED is down"
      case without retrying the permanent "no such notice" case.
    """
    stored = source.get_stored_publication_number(notice_id)
    if stored:
        return RedirectResponse(url=detail_url_for(stored), status_code=302)
    try:
        pub_num = resolve_publication_number(notice_id)
    except TedLookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502, detail=f"TED search API error: {exc}",
        ) from exc
    return RedirectResponse(url=detail_url_for(pub_num), status_code=302)


#: Lucene metacharacters. These are separators to the index analyzer, not
#: searchable characters: "AT&T" is stored as the tokens "at" and "t".
#: Escaping them instead of splitting on them produces a query that matches
#: nothing at all — "AT&T" returned zero rows where CONTAINS found two.
_LUCENE_SPECIAL = r'+-&|!(){}[]^"~*?:\/'

_SPLIT_ON = re.compile("[" + re.escape(_LUCENE_SPECIAL) + r"\s]+")


def _fulltext_query(q: str) -> str:
    """Turn a user's search string into a Lucene query for company_name_ft.

    Splits on whitespace and on the metacharacters the analyzer itself
    treats as boundaries, so the tokens here match the tokens indexed.
    Every token is required (`+`) and the last carries a prefix wildcard,
    so "siemens mob" finds "Siemens Mobility" while "siemens" alone does
    not drag in every company sharing one word.

    Tokens are lowercased. AND, OR and NOT are reserved words to the query
    parser in uppercase only, and one in a non-final position is a hard
    parse failure — searching for `") OR (1=1` raised
    ProcedureCallFailed rather than returning nothing. The index analyzer
    lowercases what it stores, so this changes no result: "+Siemens*" and
    "+siemens*" both match 722 companies.

    The index is only a candidate generator: the CONTAINS predicate
    downstream still decides what matches, so a slightly wide net costs
    nothing but a few rows.

    A token with a final sigma asks for both forms. Python lowercases a
    word-final Σ to ς, the index's analyzer lowercases every Σ to σ, so
    "ΔΗΜΟΣ" was "δημοσ" in the index and "δημος*" in the query and never
    matched; a name stored in lower case keeps its ς, so neither form alone
    will do.

    Returns "" for input with no usable tokens (all punctuation). Callers
    skip the branch rather than run an empty query.
    """
    tokens = [t.lower() for t in _SPLIT_ON.split(q.strip()) if t]
    if not tokens:
        return ""
    terms = [t + ("*" if i == len(tokens) - 1 else "") for i, t in enumerate(tokens)]
    return " ".join(
        f"+({t} {t.replace('ς', 'σ')})" if "ς" in t else f"+{t}" for t in terms)


#: How many candidates a name index may hand back to one authority or lobbyist
#: lookup. The index is a candidate generator — CONTAINS still decides what
#: matches — and must not turn into a scan by another name on a broad prefix.
#: Each candidate costs a node and a property read, ~50 us apiece on a cold
#: page cache (shared graph, 2026-10-11).
_SEARCH_CANDIDATES = 1_000


def _authority_query(lang: str | None) -> str:
    """Authorities by name, from authority_name_ft.

    This was `MATCH (a:Authority) WHERE toLower(a.name) CONTAINS ...`: every
    one of 67,016 names read on each keystroke. Matching stays on the
    published `a.name`, so "ministero" still finds the Italian node for a
    reader whose page is in German; the name returned is the translation
    where there is one.
    """
    return (
        f"CALL db.index.fulltext.queryNodes('{graph_schema.AUTHORITY_NAME_FULLTEXT}', $ft, "
        "{limit: $candidates}) YIELD node AS a "
        "WITH a WHERE toLower(a.name) CONTAINS toLower($q) "
        "RETURN a.authority_id AS authority_id, "
        f"  {authority_name_expr('a', lang)} AS name, a.name AS published, "
        "  a.country AS country "
        "LIMIT $limit"
    )


#: Lobbyists by registered name or acronym, from lobbyist_name_ft.
#:
#: This read `l.name`, `l.acronym` and `l.tr_id` from every one of 17,663
#: lobbyists on each keystroke — properties present on none of them, so it
#: never found one. The register's fields are detail_*, and the only
#: identifier is disclosure_id, the one /lobbyists/{id} takes.
_LOBBYIST_QUERY = (
    f"CALL db.index.fulltext.queryNodes('{graph_schema.LOBBYIST_NAME_FULLTEXT}', $ft, "
    "{limit: $candidates}) YIELD node AS l "
    "WITH l WHERE toLower(coalesce(l.detail_name, '')) CONTAINS toLower($q) "
    "   OR toLower(coalesce(l.detail_acronym, '')) CONTAINS toLower($q) "
    "RETURN l.disclosure_id AS disclosure_id, l.detail_name AS name, "
    "  l.detail_acronym AS acronym, l.detail_country_iso AS country, "
    "  l.detail_category AS category, l.detail_ep_passes AS ep_passes, "
    "  l.detail_cost_max AS cost_max "
    "LIMIT $limit"
)


#: How long a header-search answer is reused, in seconds (0: not at all;
#: the tests set that). The search box asks on every pause in typing, and
#: the same prefixes come back as people type, delete and retype; the
#: graph's names change when an ETL run lands, a few times a day.
SEARCH_CACHE_SECONDS_ENV = "SEARCH_CACHE_SECONDS"
_SEARCH_CACHE_DEFAULT_S = 300.0
#: How long a browser may reuse an answer without asking again.
_SEARCH_BROWSER_MAX_AGE_S = 60
_SEARCH_CACHE = KeyedStore(maxsize=4096)
#: The branches of one search run side by side, each in its own session.
#: A pool shared by all requests bounds how many queries searches send at
#: once (five per search: about six searches at a time).
_SEARCH_POOL = ThreadPoolExecutor(max_workers=32, thread_name_prefix="search")


def _search_cache_seconds() -> float:
    try:
        return float(os.environ.get(SEARCH_CACHE_SECONDS_ENV, _SEARCH_CACHE_DEFAULT_S))
    except ValueError:
        return _SEARCH_CACHE_DEFAULT_S


@router.get("/search")
@inject
# contract_source is injected to pin the dependency in the OpenAPI surface
# and keep the dishka container wired the same as the other contract endpoints,
# even though this handler reads directly from Neo4j.
def unified_search(  # pylint: disable=unused-argument,too-many-arguments
    response: Response,
    q: str = Query(..., min_length=1),
    limit: int = Query(10, ge=1, le=50),
    lang: str | None = Query(None),
    *,
    contract_source: FromDishka[ContractDataSource],
    neo4j: FromDishka[Neo4jClient],
    listed_companies: FromDishka[ListedCompanies],
):
    """Unified search across companies and authorities: the header search
    box's suggestions.

    Prioritizes: listed companies > companies with contracts > all others.
    Matches on both company name AND ticker symbol.
    Deduplicates by gmr_id (a company with multiple listings appears once).

    The answer for a query (case and spacing aside) is reused for
    SEARCH_CACHE_SECONDS, and a browser may reuse it for a minute.
    """
    query = " ".join(q.split())
    key = (query.lower(), limit, safe_lang(lang))
    computed = []

    def compute():
        computed.append(True)
        return _search_entities(neo4j, listed_companies, query, limit, safe_lang(lang))

    found = _SEARCH_CACHE.get_or_compute(key, _search_cache_seconds(), compute)
    response.headers["Cache-Control"] = f"public, max-age={_SEARCH_BROWSER_MAX_AGE_S}"
    return {"query": q, **found, "cached": not computed}


def _search_entities(  # pylint: disable=too-many-locals
    neo4j: Neo4jClient, listed_companies: ListedCompanies,
    q: str, limit: int, lang: str | None,
) -> dict:
    """The header search's branches. Listed companies first (in memory);
    then the graph branches side by side, each in its own session: they
    used to run one after another, about 90 + 185 ms for "siemens" in the
    two company branches alone.

    No branch reads a whole label: listed companies come from an in-memory
    directory, authorities and lobbyists from their name indexes. Each
    keystroke used to read ~790k records, which cost ~0.3 s with the page
    cache warm and ~10 s on the shared graph once it had turned over.
    """
    started = time.perf_counter()
    ft = _fulltext_query(q)

    def run(cypher: str, **params) -> list[dict]:
        with neo4j.session() as session:
            return session.run(cypher, **params).data()

    # 1. Listed companies matching by ticker OR name, answered from the
    # in-memory directory (src/api/listed_companies.py), which applies
    # the same rules as the query below. The query runs only until the
    # directory's first load, seconds after a start: it reads every
    # listing and its company, 605,081 db accesses for "Apple".
    #
    # Without a rank,
    # a CONTAINS-only hit ("Pineapple" contains "apple") can outrank
    # an exact-name match ("Apple Inc.") because Neo4j has no implicit
    # ordering — smoke test SEARCH-04 caught this when PINEAPPL.L
    # surfaced before AAPL for q="Apple". Score tiers:
    #   4 → name equals q exactly
    #   3 → ticker equals q exactly
    #   2 → name starts with q (Apple Inc., Apple Hospitality, ...)
    #   1 → ticker starts with q
    #   0 → name contains q (the fallback that PINEAPPLE POWER hits)
    # Within a tier, shorter names win (Apple Inc. → 10 chars beats
    # Apple Hospitality REIT, Inc. → 28 chars); alphabetical tiebreak
    # after that for determinism across reruns.
    listed = listed_companies.search(q, limit)
    if listed is None:
        listed = run(
            "MATCH (c:Company)-[:LISTED_AS]->(l:Listing) "
            "WHERE toLower(l.ticker) STARTS WITH toLower($q) "
            "   OR toLower(c.name) CONTAINS toLower($q) "
            "WITH c, l, "
            "  CASE "
            "    WHEN toLower(c.name) = toLower($q) THEN 4 "
            "    WHEN toLower(l.ticker) = toLower($q) THEN 3 "
            "    WHEN toLower(c.name) STARTS WITH toLower($q) THEN 2 "
            "    WHEN toLower(l.ticker) STARTS WITH toLower($q) THEN 1 "
            "    ELSE 0 END AS rank "
            "WITH c, max(rank) AS rank, "
            "  collect(l.ticker)[0] AS ticker, "
            "  collect(l.exchange)[0] AS exchange, "
            "  collect(l.currency)[0] AS currency "
            "RETURN c.gmr_id AS gmr_id, c.name AS name, "
            "  c.country AS country, "
            "  ticker, exchange, currency, "
            "  true AS is_active, rank "
            "ORDER BY rank DESC, size(c.name) ASC, c.name ASC "
            "LIMIT $limit",
            q=q, limit=limit,
        )
    seen = [r["gmr_id"] for r in listed]
    remaining = max(0, limit - len(listed))
    branches = {}

    # 2. Companies with contracts (procurement-only, no listing).
    # Same tier scheme as above; no ticker tier because there's no
    # Listing edge on these.
    if remaining > 0 and ft:
        branches["procurement"] = _SEARCH_POOL.submit(
            run,
            # Candidates come from the full-text index on Company.name,
            # then we check they have a contract. The old shape started
            # from (:Contract) and scanned 2.4M of them to find the
            # companies, with toLower(name) CONTAINS defeating every
            # index on the way: 5.5s for one branch of one search.
            # Measured after: 0.02-0.10s, same top-5 results.
            "CALL db.index.fulltext.queryNodes('company_name_ft', $ft) "
            "YIELD node AS c "
            "WHERE NOT c.gmr_id IN $seen "
            "  AND toLower(c.name) CONTAINS toLower($q) "
            "  AND EXISTS { (:Contract)-[:AWARDED_TO]->(c) } "
            "WITH DISTINCT c, "
            "  CASE "
            "    WHEN toLower(c.name) = toLower($q) THEN 4 "
            "    WHEN toLower(c.name) STARTS WITH toLower($q) THEN 2 "
            "    ELSE 0 END AS rank "
            "RETURN c.gmr_id AS gmr_id, c.name AS name, "
            "  c.country AS country, "
            "  null AS ticker, null AS exchange, null AS currency, "
            "  null AS is_active, rank "
            "ORDER BY rank DESC, size(c.name) ASC, c.name ASC "
            "LIMIT $remaining",
            q=q, ft=ft, seen=seen, remaining=remaining,
        )

    # 3. Cohesion-only beneficiaries (no listing, no contract) — EU
    # cohesion (Kohesio) grant recipients. They are canonical :Company
    # nodes now, so make them findable. Excludes the unnamed 'nan'
    # collapse node.
    # It runs beside the procurement branch, so it can't exclude that
    # branch's companies in the query: it asks for `limit` (more than can
    # be left once those are taken out below), in the same order.
    if remaining > 0 and ft:
        branches["cohesion"] = _SEARCH_POOL.submit(
            run,
            "CALL db.index.fulltext.queryNodes('company_name_ft', $ft) "
            "YIELD node AS c "
            "WHERE NOT c.gmr_id IN $seen "
            "  AND toLower(c.name) CONTAINS toLower($q) "
            "  AND EXISTS { (c)<-[:FILED_BY]-"
            "      (:Disclosure {system:'eu-cohesion'}) } "
            # Cypher has no `x NOT IN list` operator (that's SQL) — it must
            # be `NOT x IN list`. The old form raised CypherSyntaxError, but
            # only when this branch ran (listed+procurement < limit), so it
            # slipped past common queries and 500'd on narrower ones.
            "  AND NOT toLower(trim(coalesce(c.name, ''))) IN "
            "      ['nan', '', 'n/a', 'none', 'null', '-'] "
            "WITH DISTINCT c, "
            "  CASE WHEN toLower(c.name) = toLower($q) THEN 4 "
            "       WHEN toLower(c.name) STARTS WITH toLower($q) THEN 2 "
            "       ELSE 0 END AS rank "
            "RETURN c.gmr_id AS gmr_id, c.name AS name, "
            "  c.country AS country, "
            "  null AS ticker, null AS exchange, null AS currency, "
            "  null AS is_active, rank "
            "ORDER BY rank DESC, size(c.name) ASC, c.name ASC "
            "LIMIT $remaining",
            q=q, ft=ft, seen=seen, remaining=limit,
        )

    # Authorities — name coalesces with translation if lang given.
    # A query with no searchable token has nothing to ask the index:
    # Lucene rejects an empty query rather than returning nothing.
    if ft:
        branches["authorities"] = _SEARCH_POOL.submit(
            run, _authority_query(lang),
            q=q, ft=ft, limit=limit, candidates=_SEARCH_CANDIDATES)
        branches["lobbyists"] = _SEARCH_POOL.submit(
            run, _LOBBYIST_QUERY,
            q=q, ft=ft, limit=limit, candidates=_SEARCH_CANDIDATES)
    branches["persons"] = _SEARCH_POOL.submit(
        run,
        "MATCH (p:Person) "
        "WHERE toLower(p.first_name + ' ' + p.name) "
        "  CONTAINS toLower($q) "
        "OPTIONAL MATCH (p)-[r:DIRECTS {current: true}]->"
        "  (c:Company) "
        "RETURN DISTINCT p.person_id AS person_id, "
        "  p.first_name AS first_name, p.name AS name, "
        "  p.birth_year AS birth_year, "
        "  collect(DISTINCT c.name)[0..2] AS companies "
        "LIMIT $limit",
        q=q, limit=limit,
    )
    rows = {name: future.result() for name, future in branches.items()}

    procurement = rows.get("procurement", [])
    taken = set(seen) | {r["gmr_id"] for r in procurement}
    cohesion = [r for r in rows.get("cohesion", [])
                if r["gmr_id"] not in taken][:max(0, remaining - len(procurement))]

    company_rows = listed + procurement + cohesion
    for r in company_rows:
        r["symbol"] = r.get("ticker")
        r["search_name"] = (
            f"{r.get('name', '')} {r.get('ticker', '')}".lower()
        )
        r["search_keywords"] = r["search_name"]
        r["data_source"] = (
            "esef" if r.get("currency") not in (None, "USD")
            else "edgar"
        )
        # `rank` is only used to sort inside the Cypher; clients see
        # the ordered list, not the raw score.
        r.pop("rank", None)

    auth_rows = rows.get("authorities", [])
    # The published name beside a translated one, as on contract rows.
    for r in auth_rows:
        published = r.pop("published", None)
        r["name_original"] = published if published and published != r["name"] else None

    return {
        "companies": company_rows,
        "authorities": auth_rows,
        "persons": rows["persons"],
        "lobbyists": rows.get("lobbyists", []),
        "timing_ms": {"total": round((time.perf_counter() - started) * 1000, 1)},
    }
