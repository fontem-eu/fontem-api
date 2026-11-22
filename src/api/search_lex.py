"""Search over the thin lexical table, ranked by connectedness.

``search.entity_lex`` (deployment/sql/search_lex.sql) holds what the lexical
branch reads — the name vectors, the filters, and the rank the nightly job
writes (src/etl/search_rank.py) — in about a tenth of the space of
``search.entity_embeddings``, so it stays in memory. A common word scores
its tens of thousands of name matches there instead of reading a page of
the big table for each.

Ranking, in one place:

* the lexical branch orders its matches by text score weighted by the
  entity's importance, so of 60,000 names containing "group" the
  candidates kept are the most connected ones, not an arbitrary hundred;
* the vector branch is unchanged (HNSW on the big table);
* the two are fused by reciprocal rank as before, and the fused score is
  weighted by importance again — that is what keeps a semantically-near
  but unconnected name ("ENERGOICE" for "energy") under the real ones;
* records SAME_AS joins are one result, shown by the best-scoring record
  (an authority rather than a company when the cluster holds both: one
  public body under two labels), and so are a buyer's re-publications of
  one contract (dedupe_key).

Importance is the sum over relationship types of ln(1 + count), so being
connected in many ways counts for more than many links of one kind (DZ Bank
issues 47,000 listed instruments). See search_rank.py.

Until the rank job has backfilled the table and built its indexes, the
router keeps the old query on the big table: ``ready()`` says which.
"""
from __future__ import annotations

import logging
import threading
import time

import psycopg

logger = logging.getLogger(__name__)

#: How strongly importance lifts a result: the score is multiplied by
#: (1 + importance / IMPORTANCE_SCALE). Importance runs from 0 (nothing
#: links to it) to about 20 (a bank with listings, subsidiaries, contracts
#: and a Wikidata item). Tuned on prod data (2026-10-22) over bank, group,
#: energy, deutsche bahn, kinder, solar power: at 4, short unconnected
#: names that match both branches ("SULLY GROUP") still beat Erste Group;
#: at 2 the connected entities lead and exact names still win rare queries.
IMPORTANCE_SCALE = 2.0

#: The vector branch's weight in the fusion. It finds what no name
#: matches (translations, synonyms), but for a common word its nearest
#: neighbours are short names that are nothing but the word — counted in
#: full, a name in both branches outscored every connected one.
VECTOR_WEIGHT = 0.5

#: Candidates each branch contributes before fusing and de-duplicating.
#: Enough for the first page with room for clusters to collapse; grows with
#: the offset so "load more" keeps finding results past the first hundred,
#: and stops growing where the cost would outrun anyone still paging.
MIN_CANDIDATES = 100
MAX_CANDIDATES = 2000

#: How much a result near the reader is lifted: the score is multiplied by
#: (1 + boost) for the reader's NUTS 3 region, NUTS 2, NUTS 1 or country, in
#: any NUTS version the data is coded in (src/data/nuts_locate.nearby). Tuned
#: on prod data (2026-11-20): at half these, "water supply" near Athens still
#: led with a Malawian tender; at these, Athens' water utilities and the
#: Attica cohesion projects lead, "hospital" near Lisbon brings Hospital da
#: Luz up, and exact names ("Fur Free Europe", "Deutsche Bahn") still win.
NEAR_BOOST = {"level3": 2.0, "level2": 1.0, "level1": 0.6, "country": 0.4}

#: A result whose whole name is the query ("Fur Free Europe") or contains it
#: as a phrase: its score is multiplied by (1 + bonus). Without it a short
#: unconnected name that IS the query lost to connected names that merely
#: contain its words. For a one-word query every name match is a phrase match,
#: so the phrase bonus changes nothing there.
EXACT_BONUS = 2.0
PHRASE_BONUS = 0.5

#: Connectedness for a result that matched only by meaning (the vector
#: branch), as a fraction of what a name match gets. At 1 (as before), a
#: well-connected company that is merely semantically near a petition's or
#: an act's title ("laboratoire glaxosmthkline" for "glyphosate") outranked
#: the unconnected result that has the words.
VECTOR_ONLY_IMPORTANCE = 0.25

_READY_TTL_S = 60.0
_ready_cache: dict[str, tuple[float, bool]] = {}
_ready_lock = threading.Lock()


def candidates(offset: int, limit: int) -> int:
    """Rows each branch keeps for a page at ``offset``."""
    return max(MIN_CANDIDATES, min(MAX_CANDIDATES, 2 * (offset + limit + 1)))


def ready(dsn: str) -> bool:
    """Whether the thin table is complete, indexed and ranked, cached per process.

    The rank job records ``backfill`` in search.lex_state once every row
    that predates the trigger has been copied and the GIN indexes exist,
    and ``ranks`` when a ranking has been applied. Both: switching over
    between the two served unranked results while the first ranking — the
    heaviest write the job makes — was rewriting the table under the
    queries (fontem-shared, 2026-10-22). Any failure to tell — no table, no
    row, no database — is "not ready": the old query still works.
    """
    now = time.monotonic()
    with _ready_lock:
        hit = _ready_cache.get(dsn)
        if hit and now - hit[0] < _READY_TTL_S:
            return hit[1]
    value = False
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.read_only = True
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = 2000")
                cur.execute(
                    "SELECT count(*) = 2 FROM search.lex_state"
                    " WHERE (key = 'backfill' AND value ? 'done_at')"
                    "    OR (key = 'ranks' AND value ? 'computed_at')"
                )
                rows = cur.fetchall()
                # Strictly True: anything else — no rows, a stray answer —
                # leaves the old query in place.
                value = bool(rows) and rows[0][0] is True
    except Exception:  # pylint: disable=broad-except
        logger.debug("search: thin table not ready", exc_info=True)
        value = False
    with _ready_lock:
        _ready_cache[dsn] = (now, value)
    return value


def ranking_params(near: str | None) -> dict:
    """The ranking's tunables and the reader's region, as query parameters."""
    params = {
        "imp_scale": IMPORTANCE_SCALE, "vec_weight": VECTOR_WEIGHT,
        "exact_bonus": EXACT_BONUS, "phrase_bonus": PHRASE_BONUS,
        "vec_only_imp": VECTOR_ONLY_IMPORTANCE,
        "near3": None, "near2": None, "near1": None, "near_country": None,
        "near_w3": NEAR_BOOST["level3"], "near_w2": NEAR_BOOST["level2"],
        "near_w1": NEAR_BOOST["level1"], "near_w0": NEAR_BOOST["country"],
    }
    if near:
        # Imported here: the router's module import stays free of the
        # boundary files until a search actually asks for a region.
        from src.data.nuts_locate import nearby  # pylint: disable=import-outside-toplevel
        region = nearby(near)
        params.update({
            "near3": list(region.level3) or None, "near2": list(region.level2) or None,
            "near1": list(region.level1) or None,
            "near_country": _NUTS_COUNTRY_ISO3.get(region.country),
        })
    return params


#: NUTS country codes -> the alpha-3 the search rows carry (EL is Greece, UK
#: the United Kingdom until it left NUTS).
_NUTS_COUNTRY_ISO3 = {
    "AT": "AUT", "BE": "BEL", "BG": "BGR", "CY": "CYP", "CZ": "CZE", "DE": "DEU",
    "DK": "DNK", "EE": "EST", "EL": "GRC", "ES": "ESP", "FI": "FIN", "FR": "FRA",
    "HR": "HRV", "HU": "HUN", "IE": "IRL", "IT": "ITA", "LT": "LTU", "LU": "LUX",
    "LV": "LVA", "MT": "MLT", "NL": "NLD", "PL": "POL", "PT": "PRT", "RO": "ROU",
    "SE": "SWE", "SI": "SVN", "SK": "SVK", "AL": "ALB", "CH": "CHE", "IS": "ISL",
    "LI": "LIE", "ME": "MNE", "MK": "MKD", "NO": "NOR", "RS": "SRB", "TR": "TUR",
    "UK": "GBR", "XK": "XKX",
}


def reset_ready_cache() -> None:
    """For tests."""
    with _ready_lock:
        _ready_cache.clear()


def _filters(alias: str, types: bool = True) -> str:
    """The facet filters, against the columns both tables share."""
    a = alias
    parts = [
        f"(%(country)s::text IS NULL OR {a}.country = %(country)s)",
        f"(%(date_from)s::date IS NULL OR {a}.event_date >= %(date_from)s::date)",
        f"(%(date_to)s::date   IS NULL OR {a}.event_date <= %(date_to)s::date)",
        (f"(%(nuts)s::text IS NULL OR {a}.nuts LIKE %(nuts)s || '%%'"
         f" OR (%(nuts_country_iso3)s::text IS NOT NULL AND {a}.country = %(nuts_country_iso3)s))"),
        f"(%(sector)s::text IS NULL OR {a}.sector = %(sector)s)",
    ]
    if types:
        parts.insert(0, f"(%(types)s::text[] IS NULL OR {a}.entity_type = ANY(%(types)s))")
    return "\n    AND ".join(parts)


_MATCH = ("(l.name_lex @@ plainto_tsquery('simple', %(q)s)"
          " OR l.name_lex_i18n @@ plainto_tsquery('simple', %(q)s))")

# Normalised by length (ts_rank's flag 1): of two names containing the
# query, the shorter is the closer match — "Deutsche Bahn AG" before a
# tender for "PR agencies for the Deutsche Bahn brand".
_TSQ = "plainto_tsquery('simple', %(q)s)"
_TEXT_SCORE = (f"GREATEST(ts_rank(l.name_lex, {_TSQ}, 1),"
               f" ts_rank(coalesce(l.name_lex_i18n, ''::tsvector), {_TSQ}, 1))")

def _near(alias: str) -> str:
    """The proximity lift of a row to the reader's region: 0 when no region
    was given or the row is elsewhere (see NEAR_BOOST)."""
    a = alias
    return (f"(CASE WHEN left({a}.nuts, 5) = ANY(%(near3)s) THEN %(near_w3)s"
            f" WHEN left({a}.nuts, 4) = ANY(%(near2)s) THEN %(near_w2)s"
            f" WHEN left({a}.nuts, 3) = ANY(%(near1)s) THEN %(near_w1)s"
            f" WHEN {a}.country = %(near_country)s THEN %(near_w0)s"
            " ELSE 0 END)")


# Whole name equal to the query, or the query as a phrase inside it.
_EXACT = ("(CASE WHEN l.name_lex = to_tsvector('simple', %(q)s) THEN %(exact_bonus)s"
          " WHEN l.name_lex @@ phraseto_tsquery('simple', %(q)s) THEN %(phrase_bonus)s"
          " ELSE 0 END)")

_LEX = f"""
lex AS (
  SELECT l.entity_type, l.entity_id, {_EXACT} AS exact,
         ROW_NUMBER() OVER (
           ORDER BY {_TEXT_SCORE} * (1 + l.importance / %(imp_scale)s)
                    * (1 + {_EXACT}) * (1 + {_near("l")}) DESC,
                    l.entity_type, l.entity_id
         ) AS rk
  FROM search.entity_lex l
  WHERE {_MATCH}
    AND {_filters("l")}
  ORDER BY rk
  LIMIT %(cand)s
)"""

_VEC = f"""
vec AS (
  SELECT e.entity_type, e.entity_id,
         ROW_NUMBER() OVER (ORDER BY e.embedding <=> %(qvec)s::vector) AS rk
  FROM search.entity_embeddings e
  WHERE e.encoder_id = %(enc)s
    AND {_filters("e")}
  ORDER BY e.embedding <=> %(qvec)s::vector
  LIMIT %(cand)s
)"""

# Fuse, weight by importance, keep one record per cluster, then read the
# page's display columns from the big table by key.
_TAIL = f"""
ranked AS (
  SELECT f.entity_type, f.entity_id, f.lex_rank, f.vec_rank,
         coalesce(x.importance, 0)        AS importance,
         coalesce(x.member_importance, 0) AS member_importance,
         coalesce(x.cluster_id, x.dedupe_key, f.entity_type || ':' || f.entity_id) AS cluster_key,
         ((f.lex_rrf * (1 + coalesce(x.importance, 0) / %(imp_scale)s)
           + f.vec_rrf * (1 + coalesce(x.importance, 0) / %(imp_scale)s
                          * (CASE WHEN f.lex_rank IS NULL THEN %(vec_only_imp)s ELSE 1 END)))
          * (1 + f.exact) * (1 + {_near("x")}))::real AS score
  FROM fused f
  LEFT JOIN search.entity_lex x USING (entity_type, entity_id)
),
-- A cluster ranks by its best record. The record shown is that one,
-- except that a company never stands for a cluster holding an authority:
-- a public body the Recovery Fund lists as a :Company is SAME_AS its TED
-- :Authority, and the owner's model is that the two together are an
-- authority (fontem/gitops#765).
clustered AS (
  SELECT r.*,
         max(r.score) OVER w AS cluster_score,
         (r.entity_type = 'company'
          AND bool_or(r.entity_type = 'authority') OVER w) AS demoted
  FROM ranked r
  WINDOW w AS (PARTITION BY r.cluster_key)
),
one_per_cluster AS (
  SELECT DISTINCT ON (cluster_key) *
  FROM clustered
  ORDER BY cluster_key, demoted, score DESC, member_importance DESC, entity_type, entity_id
),
page AS (
  SELECT * FROM one_per_cluster
  ORDER BY cluster_score DESC, entity_type, entity_id
  LIMIT %(limit_plus_one)s
)
SELECT p.entity_type, p.entity_id, e.embed_text, e.country, e.event_date,
       e.nuts, e.sector, e.meta, p.lex_rank, p.vec_rank,
       p.cluster_score AS rrf_score, p.importance
FROM page p
JOIN search.entity_embeddings e USING (entity_type, entity_id)
ORDER BY p.cluster_score DESC, p.entity_type, p.entity_id;
"""

SQL_HYBRID = f"""
WITH {_LEX.strip()},
{_VEC.strip()},
fused AS (
  SELECT COALESCE(l.entity_type, v.entity_type) AS entity_type,
         COALESCE(l.entity_id, v.entity_id)     AS entity_id,
         l.rk AS lex_rank, v.rk AS vec_rank, coalesce(l.exact, 0) AS exact,
         (CASE WHEN l.rk IS NULL THEN 0 ELSE 1.0 / (60 + l.rk) END) AS lex_rrf,
         (CASE WHEN v.rk IS NULL THEN 0 ELSE %(vec_weight)s / (60 + v.rk) END) AS vec_rrf
  FROM lex l
  FULL OUTER JOIN vec v USING (entity_type, entity_id)
),
{_TAIL.strip()}
"""

SQL_LEXICAL_ONLY = f"""
WITH {_LEX.strip()},
fused AS (
  SELECT entity_type, entity_id, rk AS lex_rank, NULL::bigint AS vec_rank, exact,
         1.0 / (60 + rk) AS lex_rrf, 0::float8 AS vec_rrf
  FROM lex
),
{_TAIL.strip()}
"""

#: Matches per type over everything that matched by name — not just the
#: page shown — ignoring the type filter, counting a cluster once. This is
#: what the type facets show.
SQL_COUNTS = f"""
SELECT l.entity_type,
       count(DISTINCT coalesce(l.cluster_id, l.dedupe_key, l.entity_type || ':' || l.entity_id)) AS n
FROM search.entity_lex l
WHERE {_MATCH}
  AND {_filters("l", types=False)}
GROUP BY l.entity_type;
"""

#: For /search/health: what the rank job last recorded.
SQL_STATE = "SELECT key, value, updated_at FROM search.lex_state"
