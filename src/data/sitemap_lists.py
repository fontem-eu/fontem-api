"""Which entity pages the sitemaps advertise, precomputed nightly.

The entity sitemap shards name the most important pages of each kind in
each country: too much to work out per request across ~160 shards. So the
nightly rank job (src/etl/entity_ranks.py) picks them all into
``search.sitemap_entry``, and the shard endpoints read that small table.

"Most important" is the rank job's own score: ``importance`` (breadth of
relationships, summed over a SAME_AS cluster) for companies, public bodies
and cohesion grants, one record per cluster; value for contracts, which the
graph cannot rank (two edges each), read from the graph a page of the
country's buyers at a time. Lobbyists are listed whole, under one file.
Every actively listed company is kept too, whatever its rank: the company
shards name those first.
"""
from __future__ import annotations

import json
import os

import psycopg
from neo4j import READ_ACCESS

from src.data.graph._value_quality import canonical_predicate, trusted_value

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
  FROM search.entity_rank
  WHERE entity_type IN ('company', 'authority', 'eu_cohesion')
    AND country = ANY(%(countries)s) AND importance > 0
  ORDER BY entity_type, coalesce(cluster_id, entity_id), member_importance DESC, entity_id
), ranked AS (
  SELECT entity_type, country, entity_id,
         row_number() OVER (PARTITION BY entity_type, country
                            ORDER BY importance DESC, entity_id) AS pos
  FROM picked
), lobbyists AS (
  SELECT entity_type, ''::text AS country, entity_id,
         row_number() OVER (ORDER BY importance DESC, entity_id) AS pos
  FROM search.entity_rank
  WHERE entity_type = %(lobbying)s
)
SELECT entity_type, country, pos, entity_id FROM ranked
 WHERE pos <= (%(limits)s::jsonb ->> entity_type)::int
UNION ALL
SELECT entity_type, country, pos, entity_id FROM lobbyists
"""

_BUYERS = "MATCH (a:Authority) WHERE a.country = $code RETURN a.authority_id AS id ORDER BY id"

#: The most valuable contracts of one page of buyers, by the id their page is
#: reached by. An OJ S reference ("2017/S 153-317645") names the same notice as
#: its publication number, under which all but a handful have a twin ranked in
#: its own right: listing both would name one page twice.
_LARGEST = f"""
UNWIND $ids AS id
MATCH (a:Authority {{authority_id: id}})-[:AWARDED]->(ct:Contract)
WHERE {canonical_predicate('ct')}
WITH DISTINCT ct, {trusted_value('ct')} AS eur
WITH coalesce(ct.ted_notice_id, ct.contract_key) AS id, eur
WHERE eur > 0 AND id IS NOT NULL AND NOT id CONTAINS '/'
RETURN id, eur ORDER BY eur DESC, id LIMIT $limit
"""
#: Buyers per graph transaction, as src/etl/country_contracts.py reads them.
_BUYERS_PAGE = 300


#: The entity type the listed companies are kept under.
LISTED = "listed_company"

#: Every actively listed company in the covered countries, in one read that
#: starts from the listings (26k; 5.5 s on prod, 2026-12-20). The company
#: shard used to ask per country on every request: 13 s for France, and a
#: cold one answered 500 at its 30 s bound, which is what a crawler got.
_LISTED = """
MATCH (l:Listing) WHERE l.active
WITH l
MATCH (c:Company)-[:LISTED_AS]->(l)
WHERE c.gmr_id IS NOT NULL AND c.country IN $countries
RETURN DISTINCT c.country AS country, c.gmr_id AS id
ORDER BY country, id
"""


def listed_companies(driver) -> dict[str, list[str]]:
    """The actively listed companies' ids, by country."""
    out: dict[str, list[str]] = {}
    with driver.session(default_access_mode=READ_ACCESS) as session:
        for r in session.run(_LISTED, countries=list(COUNTRIES)):
            out.setdefault(r["country"], []).append(r["id"])
    return out


def largest_contracts(driver, code: str, limit: int) -> list[str]:
    """The ids of the ``limit`` most valuable contracts ``code``'s buyers awarded."""
    with driver.session(default_access_mode=READ_ACCESS) as session:
        buyers = [r["id"] for r in session.run(_BUYERS, code=code) if r["id"]]
        best: dict[str, float] = {}
        for start in range(0, len(buyers), _BUYERS_PAGE):
            rows = session.run(_LARGEST, ids=buyers[start:start + _BUYERS_PAGE], limit=limit)
            best.update((r["id"], r["eur"]) for r in rows)
            best = dict(sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))[:limit])
    return list(best)


def dsn() -> str | None:
    """The search Postgres, in the form psycopg takes; None when unset."""
    raw = os.environ.get("SEARCH_DATABASE_URL") or os.environ.get("EVENTS_DATABASE_URL")
    if not raw:
        return None
    return (raw.replace("postgresql+asyncpg://", "postgresql://")
               .replace("postgresql+psycopg://", "postgresql://"))


def rebuild(conn: psycopg.Connection, driver) -> dict[str, int]:
    """Replace the lists in one transaction; returns rows per entity type.

    The contracts and the listed companies are read from the graph first, so
    the transaction is short.
    DELETE rather than TRUNCATE: a shard read meanwhile sees yesterday's list
    instead of waiting on an exclusive lock.
    """
    contracts = [("contract", code, pos, entity_id) for code in COUNTRIES
                 for pos, entity_id in enumerate(
                     largest_contracts(driver, code, PER_COUNTRY["contract"]), 1)]
    listed = [(LISTED, code, pos, entity_id)
              for code, ids in sorted(listed_companies(driver).items())
              for pos, entity_id in enumerate(ids, 1)]
    with conn.cursor() as cur:
        cur.execute(DDL)
        cur.execute("DELETE FROM search.sitemap_entry")
        cur.execute(_REBUILD, {
            "countries": list(COUNTRIES),
            "limits": json.dumps(PER_COUNTRY),
            "lobbying": LOBBYING,
        })
        with cur.copy("COPY search.sitemap_entry (entity_type, country, pos, entity_id)"
                      " FROM STDIN") as copy:
            for row in contracts + listed:
                copy.write_row(row)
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
