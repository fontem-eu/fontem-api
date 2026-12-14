"""Unified hybrid search — pgvector cosine + tsvector lexical, RRF fusion.

Backs `GET /api/search/results` from the UI. One Postgres query, all
entity types in one relevance-ranked list, no per-type Cypher fan-out
and no cross-store federation.

Retrieval:
  * dense — linguistics /embed (default minilm-local, 384-dim) → cosine
    over search.entity_embeddings.embedding (HNSW index).
  * sparse — plainto_tsquery('simple', $q) match on the same row's
    name_lex tsvector (GIN index).
  * merge — Reciprocal Rank Fusion, constant 60, weights 1/1.

The 'simple' tsquery config means no per-language stop-word stripping.
Deliberate: we serve 24 EU locales and query language isn't reliably
known. Cost is that lexical ranking treats "the" as a real term; if
that becomes visible as noise we detect language + swap the tsquery
config, or reintroduce a keywords-endpoint call in front. For now,
keep the path simple.

Degradations:
  * linguistics /embed unreachable → falls back to lexical-only. Users
    still get results (no cross-lingual / paraphrase recall) rather
    than a blank page.
  * SEARCH_DATABASE_URL unset → 503 with an operator-visible message.

Response shape mirrors what the SearchView Vue component reads: each
result has `title` (parsed from embed_text[0]) + `subtitle` (embed_text[1])
+ `context` (remainder) + `type`, `id`, `country`, `date`, `meta`.
`counts` groups the returned page by type (drives the facet sidebar);
`has_more` is a peek at (limit+1) rows.
"""
from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated, Any

import psycopg
from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Query, Response
import pycountry

from src.api import graph_schema, parliament_texts, search_lex
from src.analysis.contract_data_source import ContractDataSource
from src.api.lang import safe_lang
from src.data.linguistics.client import LinguisticsClient
from src.search.model import Filters
from src.search.scoring import Near
from src.search.service import Asked, SearchService

# ISO alpha-2 → alpha-3 lookup for the NUTS-0 country fallback below.
# Contract/authority events in the search table only carry the alpha-3
# country (`PRT`) — a nuts=PT query needs the alpha-3 form to match.
_ISO2_TO_ISO3: dict[str, str] = {c.alpha_2: c.alpha_3 for c in pycountry.countries}


def _nuts_country_iso3(nuts: str | None) -> str | None:
    """When `nuts` is a 2-letter (NUTS-0) code, return its ISO alpha-3
    form. Returns None for deeper NUTS codes (PT18, PT170) or unknown 2-letter
    inputs — the SQL fallback clause treats None as "no country match"."""
    if nuts is not None and len(nuts) == 2:
        return _ISO2_TO_ISO3.get(nuts)
    return None


logger = logging.getLogger(__name__)

_COUNTRY = re.compile(r"^[A-Z]{3}$")

router = APIRouter(prefix="/search", tags=["search"])


# LIMIT is +1 so we can tell has_more without a second COUNT.
_SQL_HYBRID = """
WITH lex AS (
  SELECT entity_type, entity_id, embed_text, country, event_date,
         nuts, sector, meta,
         ROW_NUMBER() OVER (
           ORDER BY GREATEST(ts_rank(name_lex, plainto_tsquery('simple', %(q)s)), ts_rank(coalesce(name_lex_i18n, ''::tsvector), plainto_tsquery('simple', %(q)s))) DESC
         ) AS rk
  FROM search.entity_embeddings
  WHERE (name_lex @@ plainto_tsquery('simple', %(q)s) OR name_lex_i18n @@ plainto_tsquery('simple', %(q)s))
    AND (%(country)s::text IS NULL OR country = %(country)s)
    AND (%(types)s::text[] IS NULL OR entity_type = ANY(%(types)s))
    AND (%(date_from)s::date IS NULL OR event_date >= %(date_from)s::date)
    AND (%(date_to)s::date   IS NULL OR event_date <= %(date_to)s::date)
    AND (
      %(nuts)s::text IS NULL
      OR nuts LIKE %(nuts)s || '%%'
      OR (%(nuts_country_iso3)s::text IS NOT NULL
          AND country = %(nuts_country_iso3)s)
    )
    AND (%(sector)s::text IS NULL OR sector = %(sector)s)
  ORDER BY rk
  LIMIT 100
),
vec AS (
  SELECT entity_type, entity_id, embed_text, country, event_date,
         nuts, sector, meta,
         ROW_NUMBER() OVER (ORDER BY embedding <=> %(qvec)s::vector) AS rk
  FROM search.entity_embeddings
  WHERE encoder_id = %(enc)s
    AND (%(country)s::text IS NULL OR country = %(country)s)
    AND (%(types)s::text[] IS NULL OR entity_type = ANY(%(types)s))
    AND (%(date_from)s::date IS NULL OR event_date >= %(date_from)s::date)
    AND (%(date_to)s::date   IS NULL OR event_date <= %(date_to)s::date)
    AND (
      %(nuts)s::text IS NULL
      OR nuts LIKE %(nuts)s || '%%'
      OR (%(nuts_country_iso3)s::text IS NOT NULL
          AND country = %(nuts_country_iso3)s)
    )
    AND (%(sector)s::text IS NULL OR sector = %(sector)s)
  ORDER BY embedding <=> %(qvec)s::vector
  LIMIT 100
)
SELECT
  COALESCE(l.entity_type, v.entity_type) AS entity_type,
  COALESCE(l.entity_id, v.entity_id)     AS entity_id,
  COALESCE(l.embed_text, v.embed_text)   AS embed_text,
  COALESCE(l.country, v.country)         AS country,
  COALESCE(l.event_date, v.event_date)   AS event_date,
  COALESCE(l.nuts, v.nuts)               AS nuts,
  COALESCE(l.sector, v.sector)           AS sector,
  COALESCE(l.meta, v.meta)               AS meta,
  l.rk AS lex_rank,
  v.rk AS vec_rank,
  (
    (CASE WHEN l.rk IS NULL THEN 0 ELSE 1.0 / (60 + l.rk) END) +
    (CASE WHEN v.rk IS NULL THEN 0 ELSE 1.0 / (60 + v.rk) END)
  )::real AS rrf_score
FROM lex l
FULL OUTER JOIN vec v USING (entity_type, entity_id)
ORDER BY rrf_score DESC
LIMIT %(limit_plus_one)s;
"""

_SQL_LEXICAL_ONLY = """
SELECT entity_type, entity_id, embed_text, country, event_date,
       nuts, sector, meta,
       ROW_NUMBER() OVER (
         ORDER BY GREATEST(ts_rank(name_lex, plainto_tsquery('simple', %(q)s)), ts_rank(coalesce(name_lex_i18n, ''::tsvector), plainto_tsquery('simple', %(q)s))) DESC
       ) AS lex_rank,
       NULL::int AS vec_rank,
       GREATEST(ts_rank(name_lex, plainto_tsquery('simple', %(q)s)), ts_rank(coalesce(name_lex_i18n, ''::tsvector), plainto_tsquery('simple', %(q)s)))::real AS rrf_score
FROM search.entity_embeddings
WHERE (name_lex @@ plainto_tsquery('simple', %(q)s) OR name_lex_i18n @@ plainto_tsquery('simple', %(q)s))
  AND (%(country)s::text IS NULL OR country = %(country)s)
  AND (%(types)s::text[] IS NULL OR entity_type = ANY(%(types)s))
    AND (%(date_from)s::date IS NULL OR event_date >= %(date_from)s::date)
    AND (%(date_to)s::date   IS NULL OR event_date <= %(date_to)s::date)
  AND (
    %(nuts)s::text IS NULL
    OR nuts LIKE %(nuts)s || '%%'
    OR (%(nuts_country_iso3)s::text IS NOT NULL
        AND country = %(nuts_country_iso3)s)
  )
  AND (%(sector)s::text IS NULL OR sector = %(sector)s)
ORDER BY rrf_score DESC
LIMIT %(limit_plus_one)s;
"""


def _page_counts(rows: list[dict]) -> dict[str, int]:
    """Results per type on one page."""
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["entity_type"]] = counts.get(r["entity_type"], 0) + 1
    return counts


def _search_dsn() -> str | None:
    dsn = os.environ.get("SEARCH_DATABASE_URL") or os.environ.get("EVENTS_DATABASE_URL")
    if not dsn:
        return None
    return (dsn.replace("postgresql+asyncpg://", "postgresql://")
               .replace("postgresql+psycopg://", "postgresql://"))


def _require_dsn() -> str:
    if dsn := _search_dsn():
        return dsn
    raise HTTPException(
        status_code=503,
        detail="search unavailable (SEARCH_DATABASE_URL / EVENTS_DATABASE_URL unset)")


def _vec_literal(v: list[float]) -> str:
    """pgvector accepts a stringified list literal '[0.1,-0.2,...]'."""
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


def _shape_row(row: dict) -> dict:
    """Map a raw search row to the shape SearchView.vue expects.

    embed_text was composed by fontem-embedding-sink as:
      "<title> — <aliases-or-context> — <more-context...>"
    so title is the first segment, subtitle the second, context the rest.
    Fragile if the composer format ever changes — worth revisiting once
    we add title/subtitle columns to the sink table directly (follow-up).
    """
    text = row.get("embed_text") or ""
    parts = [p.strip() for p in text.split(" — ") if p and p.strip()]
    title = parts[0] if parts else ""
    subtitle = parts[1] if len(parts) > 1 else ""
    context = " · ".join(parts[2:]) if len(parts) > 2 else ""
    date = row.get("event_date")
    return {
        "type": row["entity_type"],
        "id": row["entity_id"],
        "title": title,
        "subtitle": subtitle,
        "context": context,
        "country": row.get("country"),
        "date": date.isoformat() if date and not isinstance(date, str) else date,
        "score": float(row["rrf_score"]),
        "meta": {
            "lex_rank": row.get("lex_rank"),
            "vec_rank": row.get("vec_rank"),
            "nuts": row.get("nuts"),
            "sector": row.get("sector"),
            # per-type extras from sink's jsonb column
            **(row.get("meta") or {}),
        },
    }


#: Result types whose card shows the contracts it won (a company) or
#: awarded (a public body), and their value: search.entity_figures, which
#: the rank job's figures step writes, counted as each page counts them.
_FIGURE_TYPES = ("company", "authority")


def _figure_keys(cols: list[str], rows: list) -> list[tuple[str, str]]:
    """The (type, id) of the rows a page shows that can carry figures."""
    i_type, i_id = cols.index("entity_type"), cols.index("entity_id")
    return [(r[i_type], r[i_id]) for r in rows if r[i_type] in _FIGURE_TYPES]


def _figures_for(conn, cur, keys: list[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    """These results' figures, by key. None where the table is not there
    yet (the search-migrate hook creates it): a card without figures, not a
    failed search — a savepoint keeps the search's own transaction whole."""
    if not keys:
        return {}
    try:
        with conn.transaction():
            cur.execute(
                "SELECT entity_type, entity_id, contracts, value_eur FROM search.entity_figures"
                " WHERE entity_type = ANY(%(figure_types)s) AND entity_id = ANY(%(figure_ids)s)",
                {"figure_types": sorted({t for t, _ in keys}),
                 "figure_ids": [i for _, i in keys]},
            )
            rows = cur.fetchall()
    except psycopg.errors.UndefinedTable:
        return {}
    wanted = set(keys)
    return {(t, i): {"contracts": int(n), "value_eur": float(v)}
            for t, i, n, v in rows if (t, i) in wanted}


def _attach_figures(results: list[dict], figures: dict[tuple[str, str], dict]) -> None:
    """Each card its figures, where it has some."""
    for r in results:
        if (r["type"], r["id"]) in figures:
            r["figures"] = figures[(r["type"], r["id"])]


def _shape_indexed_from_graph(results: list[dict], lang: str | None) -> None:
    """Cards for the kinds src/etl/search_graph_index.py indexes, in place.

    A politician's card is drawn from its meta (party, group, role).
    A legal act shows its French title to a French reader (the mirror holds
    titles in English and French), keeping the other as ``title_original``.
    A Wikidata item's card says which entity it describes: the page it opens
    is that entity's (meta.links), and its context names it.
    """
    for r in results:
        meta = r.get("meta") or {}
        if r["type"] == "legislation":
            r["subtitle"] = ", ".join(p for p in (meta.get("doc_type"), r.get("date")) if p)
            r["context"] = f"CELEX {meta.get('celex')}" if meta.get("celex") else ""
            if lang == "fr" and meta.get("title_fr") and meta.get("title_en"):
                r["title_original"], r["title"] = meta["title_en"], meta["title_fr"]
        elif r["type"] == "politician":
            r["subtitle"] = r["context"] = ""
        elif r["type"] == "wikidata":
            links = meta.get("links") or []
            names = [link.get("name") for link in links if link.get("name")]
            r["context"] = " · ".join(names[:2])


#: Result types whose title can be shown translated, and the bucket of
#: get_title_translations their id is looked up in. A contract result's id
#: is a TED notice id, a grant's its Kohesio disclosure id, an authority's
#: its authority_id (its card's title is its name).
_TRANSLATABLE = {"contract": "notices", "eu_cohesion": "cohesion", "cohesion": "cohesion",
                 "authority": "authorities"}


def _localise_titles(results: list[dict], lang: str | None,
                     source: ContractDataSource) -> None:
    """Show contract and grant titles, and authority names, in the reader's
    language, in place.

    The search index holds one text per entity, the original. Where the
    graph has a translation in ``lang``, the card shows it and keeps the
    original as ``title_original``; everything else is left as it is. A
    failure here costs the translations, never the results.
    """
    if not lang:
        return
    wanted: dict[str, list[str]] = {"notices": [], "cohesion": [], "authorities": []}
    for r in results:
        bucket = _TRANSLATABLE.get(r["type"])
        if bucket:
            wanted[bucket].append(r["id"])
    if not any(wanted.values()):
        return
    try:
        found = source.get_title_translations(
            lang, notice_ids=wanted["notices"], cohesion_ids=wanted["cohesion"],
            authority_ids=wanted["authorities"])
    except Exception:  # pylint: disable=broad-except
        logger.warning("search: title translations unavailable (lang=%s)", lang, exc_info=True)
        return
    for r in results:
        bucket = _TRANSLATABLE.get(r["type"])
        hit = found.get(bucket, {}).get(r["id"]) if bucket else None
        if hit:
            r["title_original"] = r["title"]
            r["title"] = hit["title"]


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
    # authority_type for authorities, etc.). Populated by the sink.
    nuts: Annotated[str | None, Query(max_length=8, pattern=r"^[A-Z]{2}[A-Z0-9]{0,6}$")] = None
    sector: Annotated[str | None, Query(max_length=8)] = None
    # The reader's region (a 2024 NUTS code of any level, usually the
    # estimate /geo/client-region gives): results there rank higher, nothing
    # is filtered out. Sent by the page rather than read from the request
    # here, so a cached response is never someone else's region.
    near: Annotated[str | None, Query(max_length=5, pattern=r"^[A-Z]{2}[A-Z0-9]{0,3}$")] = None
    date_from: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None
    date_to: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None


@router.get(
    "/results",
    responses={
        503: {"description": "Hybrid search store not configured."},
        504: {"description": "Search query exceeded its statement timeout."},
        500: {"description": "Search store error."},
    },
)
@inject
# pylint: disable-next=too-many-arguments,too-many-positional-arguments,too-many-locals
def search_results(
    q: Annotated[str, Query(min_length=1, max_length=200)],
    filters: Annotated[SearchFilters, Depends()],
    types: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    backend: Annotated[
        str, Query(pattern=r"^(minilm-local|labse-local|mistral-embed)$"),
    ] = "minilm-local",
    lang: Annotated[str | None, Query(max_length=8)] = None,
    *,
    linguistics: FromDishka[LinguisticsClient | None],
    contracts: FromDishka[ContractDataSource],
    stores: FromDishka[SearchService],
) -> dict[str, Any]:
    """Faceted hybrid search across every entity type in one page.

    Returns SearchView-shaped envelope:
      {query, results, counts, has_more, timing_ms, mode, backend}

    Where SEARCH_ENGINE is "stores" the stores answer themselves (src/search):
    the envelope is the same, with ``mode`` "stores", and ``partial`` naming
    the kinds whose store did not answer in time.
    """
    if graph_schema.searches_stores():
        return _stores_page(_asked(q, types, filters, lang, (limit, offset)), stores, contracts)
    dsn = _require_dsn()

    types_arr = [t.strip() for t in (types or "").split(",") if t.strip()] or None
    f = filters
    params: dict[str, Any] = {
        "q": q,
        "country": f.country,
        "types": types_arr,
        "date_from": f.date_from,
        "date_to": f.date_to,
        "nuts": f.nuts,
        "nuts_country_iso3": _nuts_country_iso3(f.nuts),
        "sector": f.sector,
        # over-fetch by 1 to detect has_more without a second COUNT
        "limit_plus_one": offset + limit + 1,
        # The thin table's query: candidates per branch, and how much
        # connectedness lifts a result (see api/search_lex.py).
        "cand": search_lex.candidates(offset, limit),
        # Connectedness, exact names, the reader's region.
        **search_lex.ranking_params(f.near),
    }
    # The thin, ranked table once the rank job has filled it; the big table
    # until then (or wherever it was never turned on).
    ranked = search_lex.ready(dsn)

    t0 = time.perf_counter()
    embedded = linguistics.embed(q, backend=backend) if linguistics is not None else None
    t_embed_ms = (time.perf_counter() - t0) * 1000

    if embedded is not None:
        qvec, encoder_id = embedded
        params["qvec"] = _vec_literal(qvec)
        params["enc"] = encoder_id
        sql = search_lex.SQL_HYBRID if ranked else _SQL_HYBRID
        mode = "hybrid"
    else:
        logger.warning(
            "linguistics /embed unavailable; falling back to lexical-only for q=%r",
            q[:50],
        )
        sql = search_lex.SQL_LEXICAL_ONLY if ranked else _SQL_LEXICAL_ONLY
        mode = "lexical_only"

    t_sql_start = time.perf_counter()
    type_counts: dict[str, int] | None = None
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.read_only = True
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = 5000")
                cur.execute(sql, params)
                cols = [d.name for d in cur.description] if cur.description else []
                raw_rows = cur.fetchall()
                if ranked:
                    cur.execute(search_lex.SQL_COUNTS, params)
                    type_counts = {t: int(n) for t, n in cur.fetchall()}
                figures = _figures_for(
                    conn, cur, _figure_keys(cols, raw_rows[offset:offset + limit]))
    except psycopg.errors.QueryCanceled as exc:
        raise HTTPException(status_code=504, detail="search timeout") from exc
    except psycopg.Error as exc:
        raise HTTPException(
            status_code=500, detail=f"search error: {str(exc)[:200]}",
        ) from exc
    t_sql_ms = (time.perf_counter() - t_sql_start) * 1000

    dict_rows = [dict(zip(cols, r)) for r in raw_rows]
    # over-fetch: the +1 row (if present) means has_more, drop it before slicing
    has_more = len(dict_rows) > offset + limit
    dict_rows = dict_rows[offset:offset + limit]

    # Per-type counts for the type facets: every name match (one per
    # cluster) on the thin table; on the big table only what this page
    # surfaced, as before — counting there is the cost being avoided.
    counts = type_counts if type_counts is not None else _page_counts(dict_rows)

    results = [_shape_row(r) for r in dict_rows]
    _attach_figures(results, figures)
    _shape_indexed_from_graph(results, safe_lang(lang))
    _localise_titles(results, safe_lang(lang), contracts)
    _register_cards(results, safe_lang(lang), contracts)
    return {
        "query": q,
        "results": results,
        "counts": counts,
        "has_more": has_more,
        "mode": mode,
        "backend": backend if mode == "hybrid" else None,
        # True when the thin, connectedness-ranked table answered.
        "ranked": ranked,
        "timing_ms": {
            "embed": round(t_embed_ms, 1),
            "sql": round(t_sql_ms, 1),
            "total": round(t_embed_ms + t_sql_ms, 1),
        },
    }


def _asked(q: str, types: str | None, f: SearchFilters, lang: str | None,
           page: tuple[int, int]) -> Asked:
    """The request as the engines take it. A country that is not a code
    matches nothing, as in the Postgres copy."""
    country = f.country.upper() if f.country else None
    return Asked(
        query=q, types=tuple(t.strip() for t in (types or "").split(",") if t.strip()) or None,
        filters=Filters(
            country=country if country is None or _COUNTRY.match(country) else "none",
            nuts=f.nuts, nuts_country=_nuts_country_iso3(f.nuts), sector=f.sector,
            date_from=f.date_from, date_to=f.date_to),
        near=_near_region(f.near), near_code=f.near, lang=safe_lang(lang),
        limit=page[0], offset=page[1])


def _near_region(near: str | None) -> Near | None:
    """The reader's region at every level, in every NUTS version."""
    if not near:
        return None
    params = search_lex.ranking_params(near)
    return Near(level3=frozenset(params["near3"] or ()), level2=frozenset(params["near2"] or ()),
                level1=frozenset(params["near1"] or ()), country=params["near_country"])


def _stores_page(asked: Asked, stores: SearchService, contracts: ContractDataSource) -> dict:
    """The page ``asked`` for, from the stores themselves."""
    answer = stores.search(asked)
    end = asked.offset + asked.limit
    # Copies: the answer is kept for the next page, and the cards below are
    # completed in place.
    results = [dict(r) for r in answer.results[asked.offset:end]]
    for result in results:
        if url := parliament_texts.search_url(result, asked.lang):
            result["meta"] = {**result["meta"], "url": url}
    _attach_stored_figures(results)
    _register_cards(results, asked.lang, contracts)
    return {
        "query": asked.query, "results": results, "counts": answer.counts,
        "has_more": len(answer.results) > end, "mode": "stores", "backend": None,
        "ranked": True, "partial": answer.partial, "timing_ms": answer.timing_ms,
    }


def _attach_stored_figures(results: list[dict]) -> None:
    """The contracts each company won or public body awarded, where the rank
    job has counted them. Cards are whole without them."""
    dsn = _search_dsn()
    keys = [(r["type"], r["id"]) for r in results if r["type"] in _FIGURE_TYPES]
    if not dsn or not keys:
        return
    try:
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            conn.read_only = True
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = 1000")
                _attach_figures(results, _figures_for(conn, cur, keys))
    except psycopg.Error:
        logger.warning("search: contract figures unavailable", exc_info=True)


@router.get("/health")
def search_health(response: Response) -> dict[str, Any]:
    """What the search rank job last did, for the monitor and the e2e gate.

    ``lex_ready``: the thin table is complete and indexed. Results are
    ranked once it is and a ranking has been applied (``ranks``).
    ``ranks_age_hours``: hours since the ranks were last computed —
    the nightly job keeps it under a day; the Uptime Kuma monitor alerts
    past 30. ``type_indexes``: the types with a vector index of their own
    and any still waiting for one (the rank job builds them);
    ``graph_index``: what etl-search-graph-index last indexed. Always a 200
    with whatever is known; a missing store, table or run shows as nulls,
    which the monitor reads as stale.
    """
    response.headers["Cache-Control"] = "no-store"
    out: dict[str, Any] = {
        "lex_ready": False,
        "backfill": None,
        "ranks": None,
        "ranks_computed_at": None,
        "ranks_age_hours": None,
    }
    dsn = _search_dsn()
    if not dsn:
        out["error"] = "search store not configured"
        return out
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.read_only = True
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = 2000")
                cur.execute(search_lex.SQL_STATE)
                state = {key: value for key, value, _ in cur.fetchall()}
    except psycopg.Error:
        out["error"] = "search state unavailable"
        return out
    backfill, ranks = state.get("backfill"), state.get("ranks")
    out["backfill"], out["ranks"] = backfill, ranks
    out["type_indexes"] = state.get("type_indexes")
    out["graph_index"] = state.get("graph_index")
    out["lex_ready"] = bool(backfill and backfill.get("done_at"))
    computed_at = (ranks or {}).get("computed_at")
    if computed_at:
        at = datetime.fromisoformat(computed_at)
        out["ranks_computed_at"] = computed_at
        out["ranks_age_hours"] = round(
            (datetime.now(timezone.utc) - at).total_seconds() / 3600, 2)
    return out
