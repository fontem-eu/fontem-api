"""Sitemap shards for graph entities, one per kind and country.

The story and core shards live in fontem-community-api, which owns that
content. These need the graph, so they are served here and routed to
by nginx; the index over there lists them.

WHY ONE SHARD PER COUNTRY
-------------------------
A single global "top N" list buries small member states. The whole of
Malta and Cyprus would sit below the German 500th, so a 50k-URL global
cut would still publish nothing from either. Sharding by country gives
every member state its own budget.

WHAT EACH SHARD LISTS
---------------------
The most important pages of each kind in that country, picked nightly by
the rank job into ``search.sitemap_entry`` (src/data/sitemap_lists.py
says how and why). Companies also always include every actively listed
company, kept in the same table. Until the first nightly run after a
deploy has built the lists, the listed companies and authorities are read
from the graph and the newer kinds publish an empty set — the pages exist
either way; only the advertising waits.

ONLY PAGES WITH SOMETHING TO SAY (2026-12-24)
--------------------------------------------
fontem-web marks a record page under 150 words `noindex, follow`, and a
sitemap should not name pages that ask not to be indexed. Listed funds
(median 58 words as Googlebot gets them) and venues (50) are under the line,
so their shards are served empty for now: the pages exist, are linked and
are followed, and are advertised again once they say more than the record
they restate. Legal acts need MIN_ACT_TIES relationships (sitemap_lists.py
says how the other kinds are chosen).

Contracts were under the line too (median 74 words) until their pages showed
what the record says around them (/contracts/{id}/context: the buyer and the
supplier over the years, the supplier's contracts, the buyer's others in the
sector). Sixty of the listed contracts fetched as Googlebot on 2026-12-25,
after that shipped: median 365 words, the lowest tenth 280, none under 150,
so they are advertised again.

NO <lastmod>
------------
Every URL used to carry the date the file was made. A search engine learns to
ignore a lastmod that is always today, so none is given rather than a false
one.

ALPHA-3 ONLY
------------
``country`` is alpha-3 everywhere in the graph by convention.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import os
from urllib.parse import quote
from xml.sax.saxutils import escape

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Response
from neo4j import READ_ACCESS

from src.data import sitemap_lists
from src.data.graph._value_quality import canonical_predicate, listed_value
from src.data.contract_ids import url_id
from src.data.graph.graph_parliament_source import GraphParliamentSource
from src.data.graph.neo4j_client import Neo4jClient

router = APIRouter(tags=["sitemap"])

#: The public host. dargle.eu since the rebrand: the index that names
#: these shards is served from it, and a sitemap may only list URLs on its
#: own host — fontem.eu URLs here were dropped by every crawler.
_CANONICAL_URL = os.environ.get("CANONICAL_URL", "https://dargle.eu")

COUNTRIES = sitemap_lists.COUNTRIES

#: The graph fallback's per-country cap, before the nightly lists exist.
AUTHORITIES_PER_COUNTRY = 500

#: Contracts are read as a bounded aggregation; this is belt and braces
#: against a pathological plan, not a tuning knob.
_QUERY_TIMEOUT_S = 30.0

_TOP_AUTHORITIES = f"""
MATCH (a:Authority)-[:AWARDED]->(c:Contract)
WHERE a.country = $country AND {canonical_predicate('c')} AND {listed_value('c')} IS NOT NULL
WITH a, sum({listed_value('c')}) AS total
ORDER BY total DESC
LIMIT $limit
RETURN a.authority_id AS id
"""

#: Active listings only: a delisted shell is not something to invite a
#: crawler to index.
_LISTED_COMPANIES = """
MATCH (c:Company)-[:LISTED_AS]->(l:Listing)
WHERE l.active AND c.country = $country AND c.gmr_id IS NOT NULL
RETURN DISTINCT c.gmr_id AS id
"""


def _xml(body: str) -> Response:
    return Response(
        content=body,
        media_type="application/xml",
        # Entity rankings move on ETL cadence, not per request.
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _urlset(paths: list[str], changefreq: str) -> str:
    urls = "\n".join(
        f"  <url><loc>{escape(_CANONICAL_URL)}{escape(p)}</loc>"
        f"<changefreq>{changefreq}</changefreq></url>"
        for p in paths
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}\n</urlset>\n"
    )


def _path(prefix: str, entity_id: str) -> str:
    # The page route takes the id as one encoded segment. An OJ S
    # reference ("2017/S 153-317645") is addressed by its publication
    # number instead; see contract_ids.
    if prefix == "/contract":
        entity_id = url_id(entity_id)
    return f"{prefix}/{quote(entity_id, safe='')}"


def _country_or_404(country: str) -> str:
    code = country.upper()
    if code not in COUNTRIES:
        # Explicit 404 rather than an empty urlset: an unknown code is a
        # broken link in the index, and an empty file would hide that.
        raise HTTPException(status_code=404, detail=f"unknown country {country!r}")
    return code

#: Relationships a legal act needs to be listed. On 30 sampled acts, the ones
#: with fewer made pages of 65-142 words; 14 or more kept four of the five
#: that cleared 150 (2026-12-24).
MIN_ACT_TIES = 14

#: Acts the graph ties to something besides other acts: a procedure that
#: produced them, lobbyists who follow them, sanctions or regimes under them,
#: citizens' initiatives they decided. 232k acts are mostly amendments of
#: amendments; these are the ones a page says something about, and of them
#: the ones tied to enough for a page of its own.
_LEGAL_ACTS = """
MATCH (a:LegalAct)
WHERE EXISTS { (a)<-[:PRODUCED|FOLLOWS|DESIGNATED_BY|ESTABLISHED_BY|REGISTERED_BY|ANSWERED_BY]-() }
  AND COUNT { (a)--() } >= $min_ties
RETURN a.celex AS id ORDER BY id
LIMIT 50000
"""

#: Entities on the sanctions list. People are left out: their pages are
#: kept out of search engines, as every person's page is.
_SANCTIONED_ENTITIES = """
MATCH (s:SanctionedEntity {subject_type: 'entity'})
RETURN s.entity_id AS id ORDER BY id
"""


def _read(neo4j: Neo4jClient, query: str, **params) -> list[str]:
    with neo4j.session(default_access_mode=READ_ACCESS) as session:
        with session.begin_transaction(timeout=_QUERY_TIMEOUT_S) as tx:
            return [r["id"] for r in tx.run(query, parameters=params) if r["id"]]


def _picked(entity_type: str, country: str = "") -> list[str] | None:
    """The nightly list, or None when it cannot be read (not built yet, or
    the search database is unreachable) — a shard then degrades, never 500s."""
    try:
        return sitemap_lists.read(entity_type, country)
    except Exception:  # pylint: disable=broad-exception-caught
        return None


@router.get(
    "/sitemap-authorities-{country}.xml",
    include_in_schema=False,
    responses={404: {"description": "country not covered by the platform"}},
)
@inject
def sitemap_authorities(country: str, neo4j: FromDishka[Neo4jClient]) -> Response:
    code = _country_or_404(country)
    ids = _picked("authority", code)
    if ids is None:
        ids = _read(neo4j, _TOP_AUTHORITIES, country=code, limit=AUTHORITIES_PER_COUNTRY)
    return _xml(_urlset([_path("/authority", i) for i in ids], "monthly"))


@router.get(
    "/sitemap-companies-{country}.xml",
    include_in_schema=False,
    responses={404: {"description": "country not covered by the platform"}},
)
@inject
def sitemap_companies(country: str, neo4j: FromDishka[Neo4jClient]) -> Response:
    code = _country_or_404(country)
    # The nightly list. The graph only until a build has carried listings: a
    # country with none reads the same, and costs about a second there.
    listed = (_picked(sitemap_lists.LISTED, code)
              or _read(neo4j, _LISTED_COMPANIES, country=code))
    # Listed first, then the ranked ones not already named.
    ids = list(dict.fromkeys(listed + (_picked("company", code) or [])))
    return _xml(_urlset([_path("/company", i) for i in ids], "weekly"))


@router.get(
    "/sitemap-contracts-{country}.xml",
    include_in_schema=False,
    responses={404: {"description": "country not covered by the platform"}},
)
def sitemap_contracts(country: str) -> Response:
    code = _country_or_404(country)
    ids = _picked("contract", code) or []
    return _xml(_urlset([_path("/contract", i) for i in ids], "monthly"))


@router.get(
    "/sitemap-grants-{country}.xml",
    include_in_schema=False,
    responses={404: {"description": "country not covered by the platform"}},
)
def sitemap_grants(country: str) -> Response:
    code = _country_or_404(country)
    ids = _picked("eu_cohesion", code) or []
    return _xml(_urlset([_path("/grant", i) for i in ids], "monthly"))


@router.get("/sitemap-lobbyists.xml", include_in_schema=False)
def sitemap_lobbyists() -> Response:
    ids = _picked(sitemap_lists.LOBBYING) or []
    return _xml(_urlset([_path("/lobbyist", i) for i in ids], "monthly"))


@router.get("/sitemap-politicians.xml", include_in_schema=False)
@inject
def sitemap_politicians(source: FromDishka[GraphParliamentSource]) -> Response:
    """Members of the European Parliament and the office holders who spoke
    there. Guests are left out, as their pages are out of search engines."""
    return _xml(_urlset([_path("/politician", i) for i in source.office_holders()], "weekly"))


@router.get(
    "/sitemap-funds-{country}.xml",
    include_in_schema=False,
    responses={404: {"description": "country not covered by the platform"}},
)
def sitemap_funds(country: str) -> Response:
    """Empty while a listed fund's page is thin (median 58 words)."""
    _country_or_404(country)
    return _xml(_urlset([], "monthly"))


@router.get("/sitemap-venues.xml", include_in_schema=False)
def sitemap_venues() -> Response:
    """Empty while a venue's page is thin (median 50 words)."""
    return _xml(_urlset([], "monthly"))


@router.get("/sitemap-legal-acts.xml", include_in_schema=False)
@inject
def sitemap_legal_acts(neo4j: FromDishka[Neo4jClient]) -> Response:
    ids = _read(neo4j, _LEGAL_ACTS, min_ties=MIN_ACT_TIES)
    return _xml(_urlset([_path("/act", i) for i in ids], "monthly"))


@router.get("/sitemap-sanctions.xml", include_in_schema=False)
@inject
def sitemap_sanctions(neo4j: FromDishka[Neo4jClient]) -> Response:
    return _xml(_urlset([_path("/sanction", i) for i in _read(neo4j, _SANCTIONED_ENTITIES)],
                        "monthly"))
