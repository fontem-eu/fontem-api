"""Which entity pages the sitemaps advertise, precomputed nightly.

The entity sitemap shards name the most important pages of each kind in
each country. Choosing them is a scan of search.entity_lex (9M rows, no
index on country), 2–12 s per shard — too much to pay per request across
~160 shards on the shared Postgres. So the nightly search-rank job
(src/etl/search_rank.py) picks them all in one pass (~30 s on prod,
2026-10-29) into ``search.sitemap_entry``, and the shard endpoints read
that small table.

"Most important" is the rank job's own score: ``importance`` (breadth of
relationships, summed over a SAME_AS cluster) for companies, public
bodies and cohesion grants, one record per cluster — the member a search
result would show; value for contracts, which the graph cannot rank
(two edges each). Lobbyists are listed whole: 19k, under one file.
"""
from __future__ import annotations

import json
import os

import psycopg

#: EU-27 + EEA + CH + GB, alpha-3. The set the platform covers. Kept in
#: step with ENTITY_COUNTRIES in fontem-community-api's sitemap index.
COUNTRIES: tuple[str, ...] = (
    "AUT", "BEL", "BGR", "HRV", "CYP", "CZE", "DNK", "EST", "FIN", "FRA",
    "DEU", "GRC", "HUN", "IRL", "ITA", "LVA", "LTU", "LUX", "MLT", "NLD",
    "POL", "PRT", "ROU", "SVK", "SVN", "ESP", "SWE", "ISL", "LIE", "NOR",
    "CHE", "GBR",
)

#: Pages per country, by entity type. Well inside the 50,000 URLs a
#: sitemap file may hold; sized so a new domain's crawl budget goes to the
#: pages with the most behind them.
PER_COUNTRY: dict[str, int] = {
    "company": 2000,
    "authority": 1000,
    "contract": 1000,
    "eu_cohesion": 1000,
}

#: Lobbyists have no per-country budget: all of them, in one shard.
LOBBYING = "eu_lobbying"

DDL = """
CREATE TABLE IF NOT EXISTS search.sitemap_entry (
    entity_type text    NOT NULL,
    country     text    NOT NULL,
    pos         integer NOT NULL,
    entity_id   text    NOT NULL,
    PRIMARY KEY (entity_type, country, pos)
)
"""

_REBUILD = """
INSERT INTO search.sitemap_entry (entity_type, country, pos, entity_id)
WITH picked AS (
  SELECT DISTINCT ON (entity_type, coalesce(cluster_id, entity_id))
         entity_type, entity_id, country, importance
  FROM search.entity_lex
  WHERE entity_type IN ('company', 'authority', 'eu_cohesion')
    AND country = ANY(%(countries)s) AND importance > 0
  ORDER BY entity_type, coalesce(cluster_id, entity_id), member_importance DESC, entity_id
), ranked AS (
  SELECT entity_type, country, entity_id,
         row_number() OVER (PARTITION BY entity_type, country
                            ORDER BY importance DESC, entity_id) AS pos
  FROM picked
), contracts AS (
  SELECT 'contract'::text AS entity_type, country, entity_id,
         row_number() OVER (PARTITION BY country ORDER BY value_eur DESC, entity_id) AS pos
  FROM search.entity_lex
  WHERE entity_type = 'contract' AND country = ANY(%(countries)s)
    AND value_eur IS NOT NULL
    -- An OJ S reference ("2017/S 153-317645") names the same notice as its
    -- publication number ("317645-2017"), and on prod all but 12 of them
    -- have a twin stored under that number, ranked here in its own right.
    -- Listing both would name one page twice.
    AND strpos(entity_id, '/') = 0
), lobbyists AS (
  SELECT entity_type, ''::text AS country, entity_id,
         row_number() OVER (ORDER BY importance DESC, entity_id) AS pos
  FROM search.entity_lex
  WHERE entity_type = %(lobbying)s
)
SELECT entity_type, country, pos, entity_id FROM ranked
 WHERE pos <= (%(limits)s::jsonb ->> entity_type)::int
UNION ALL
SELECT entity_type, country, pos, entity_id FROM contracts
 WHERE pos <= (%(limits)s::jsonb ->> 'contract')::int
UNION ALL
SELECT entity_type, country, pos, entity_id FROM lobbyists
"""


def dsn() -> str | None:
    """The search Postgres, in the form psycopg takes; None when unset."""
    raw = os.environ.get("SEARCH_DATABASE_URL") or os.environ.get("EVENTS_DATABASE_URL")
    if not raw:
        return None
    return (raw.replace("postgresql+asyncpg://", "postgresql://")
               .replace("postgresql+psycopg://", "postgresql://"))


def rebuild(conn: psycopg.Connection) -> dict[str, int]:
    """Replace the lists in one transaction; returns rows per entity type.

    DELETE rather than TRUNCATE: a shard read during the ~30 s rebuild
    sees yesterday's list instead of waiting on an exclusive lock.
    """
    with conn.cursor() as cur:
        cur.execute(DDL)
        cur.execute("DELETE FROM search.sitemap_entry")
        cur.execute(_REBUILD, {
            "countries": list(COUNTRIES),
            "limits": json.dumps(PER_COUNTRY),
            "lobbying": LOBBYING,
        })
        cur.execute("SELECT entity_type, count(*) FROM search.sitemap_entry GROUP BY 1")
        return dict(cur.fetchall())


def read(entity_type: str, country: str = "") -> list[str] | None:
    """One shard's entity ids in order; None when the lists are not built yet."""
    target = dsn()
    if not target:
        return None
    with psycopg.connect(target, connect_timeout=5) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('search.sitemap_entry') IS NOT NULL")
            if not cur.fetchone()[0]:
                return None
            cur.execute(
                "SELECT entity_id FROM search.sitemap_entry "
                "WHERE entity_type = %s AND country = %s ORDER BY pos",
                (entity_type, country),
            )
            return [r[0] for r in cur.fetchall()]
