"""Rank search results by connectedness, and keep the thin search table whole.

Nightly, in two steps (deployment-etl/templates/cronjob-search-rank.yaml):

1. **Backfill**, until it has finished once. ``search.entity_lex``
   (deployment/sql/search_lex.sql) is kept in step by a trigger from the
   moment the migration creates it; the rows that predate the trigger are
   copied here, a block range of the big table at a time, resuming where
   the last run stopped. Then the GIN indexes are built concurrently and
   ``lex_state['backfill']`` is written — the search router switches to
   the thin table when it sees it.

2. **Ranks.** For every searchable node in the graph, count its
   relationships by type and score

       importance = Σ over types of ln(1 + count)

   so breadth beats volume: being awarded contracts AND listed AND part of
   a group AND on Wikidata outranks 47,000 listings of one kind (DZ Bank's
   LISTED_AS). Bookkeeping edges — LOCATED_IN, SAME_AS, SAME_AS_CANDIDATE,
   NOT_SAME_AS — do not count. Records joined by SAME_AS are one entity:
   their counts are summed into the cluster's importance, which every
   member carries, and their own score (member_importance) picks the
   record a search result shows. Contracts are not ranked by the graph
   (two edges each) but by value: ln(1 + value_eur / €1M).

   The counts are written to an unlogged staging table and the scores
   computed in SQL; search.entity_lex is then updated in short
   transactions, only the rows whose rank changed. ``lex_state['ranks']``
   records when; /search/health reports its age and Uptime Kuma alerts
   past 30 hours.

3. **Figures.** The contracts each company won and each public body
   awarded, and their value, for the result cards: src/etl/search_figures.py,
   over the clusters the ranks just wrote.

4. **Countries.** What each country's public buyers awarded, per year and
   per register, for its country page: src/etl/country_contracts.py.

5. **Sitemaps.** With the ranks fresh, the entity pages each sitemap shard
   advertises are picked in one pass into ``search.sitemap_entry``
   (src/data/sitemap_lists.py); ``lex_state['sitemaps']`` records when.

Reads the graph read-only, in pages of nodes ordered by their key, each
page one short transaction (prod's transaction timeout is 90 s).

Usage:
    python -m src.etl.search_rank                  # backfill if needed, then ranks
    python -m src.etl.search_rank --backfill-only
    python -m src.etl.search_rank --ranks-only
    python -m src.etl.search_rank --sitemaps-only
    python -m src.etl.search_rank --figures-only
    python -m src.etl.search_rank --countries-only
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Iterable, Iterator, Sequence

import psycopg
from neo4j import GraphDatabase, READ_ACCESS
from neo4j.exceptions import DriverError, Neo4jError
from psycopg import sql

from src.data import sitemap_lists
from src.etl.country_contracts import countries, countries_summary
from src.etl.search_figures import FIGURES_PAGE, figures, figures_summary
from src.etl.search_store import copy_rows as _copy
from src.etl.search_store import get_state as _get_state
from src.etl.search_store import now_iso as _now_iso
from src.etl.search_store import set_state as _set_state

logger = logging.getLogger(__name__)

#: Relationship types that say something about an entity's place in the
#: world. Everything else is bookkeeping (LOCATED_IN, the SAME_AS family) or
#: never touches a searchable node.
RANK_TYPES: tuple[str, ...] = (
    "AWARDED_TO", "AWARDED", "BID_ON", "LISTED_AS", "SUBSIDIARY_OF",
    "REPORTED", "FILED_BY", "SANCTIONED", "HAS_WIKI", "UNDER_PROGRAMME",
    "REGISTERED_BY", "ANSWERED_BY",
    # National registers (Zucman Z2): who owns a company, who sits on its board.
    "OWNS", "DIRECTS", "DIRECTOR_OF",
)

#: Contracts: ln(1 + value_eur / CONTRACT_VALUE_UNIT) — a €1M contract 0.7,
#: €50M 3.9, €1B 6.9: a large tender lifts above a small one without
#: outranking the banks and groups a common word is looking for (per €1,000
#: they took every top place for "energy" in the preview on prod data).
#: Values past the cap are data errors, not the largest contracts in Europe.
CONTRACT_VALUE_UNIT = 1_000_000.0
CONTRACT_VALUE_CAP = 1e10

# Rows of search.entity_lex written per transaction; how often, and how far
# apart, the rows the embedding sink held are tried again.
_APPLY_CHUNK = 5_000
_HELD_TRIES = 5
_HELD_WAIT_S = 60

LAST_SUMMARY: str | None = None


@dataclass(frozen=True)
class NodeSpec:  # pylint: disable=too-many-instance-attributes
    """How one search entity_type is found in the graph."""
    entity_type: str
    label: str
    key: str
    where: str = ""        # extra filter, e.g. on Disclosure.system
    same_as: bool = False  # SAME_AS joins records of this type
    #: A Cypher integer scored like one more relationship type, ln(1 + it),
    #: for what an entity's edges do not say (a petition's supporters).
    extra: str = ""
    #: A Cypher expression for the entity's NUTS 3 code, written to the thin
    #: table when the sink has none (companies: their LOCATED_IN region).
    nuts: str = ""
    #: A Wikidata item: it joins the cluster of the one entity it describes.
    wikidata: bool = False


#: The NUTS 3 region a company is located in, where the graph has one.
_COMPANY_NUTS = "[(n)-[:LOCATED_IN]->(r:NUTSRegion) WHERE r.level = 3 | r.code][0]"

#: A legal act's weight: an act in force outranks a repealed one, and a
#: regulation or directive in force the decisions and opinions around it; a
#: corrigendum (CELEX with a parenthesised suffix) adds nothing of its own.
_LEGAL_ACT_WEIGHT = (
    "CASE WHEN n.celex CONTAINS '(' THEN 0"
    " WHEN n.in_force = 'true' AND n.doc_type IN ['Regulation', 'Directive'] THEN 6"
    " WHEN n.in_force = 'true' THEN 2 ELSE 1 END")

SPECS: tuple[NodeSpec, ...] = (
    NodeSpec("company", "Company", "gmr_id", same_as=True, nuts=_COMPANY_NUTS),
    NodeSpec("authority", "Authority", "authority_id", same_as=True),
    NodeSpec("fund", "InvestmentFund", "gmr_id"),
    NodeSpec("eu_cohesion", "Disclosure", "disclosure_id", "n.system = 'eu-cohesion' AND "),
    NodeSpec("eu_lobbying", "Disclosure", "disclosure_id", "n.system = 'eu-lobbying' AND "),
    NodeSpec("sanction", "SanctionedEntity", "entity_id"),
    # A million signatures (the threshold for a Commission answer) score
    # ln(1 + 100) = 4.6, about a well-connected company's breadth.
    NodeSpec("petition", "Petition", "petition_id",
             extra="coalesce(toInteger(n.total_supporters), 0) / 10000"),
    NodeSpec("legislation", "LegalAct", "celex", extra=_LEGAL_ACT_WEIGHT),
    NodeSpec("wikidata", "WikidataItem", "qid", wikidata=True),
    # People national registers name (Zucman Z2, the owner's decision of
    # 2026-11-25), ranked by the companies they own and direct.
    NodeSpec("person", "Person", "gmr_id"),
    # Who speaks and votes in the European Parliament: being one counts, then
    # how much they said.
    NodeSpec("politician", "Politician", "person_id",
             extra="10 + COUNT { (n)<-[:SPOKEN_BY]-() }"),
)

#: The search key of an entity a Wikidata item describes (HAS_WIKI).
_WIKI_LINKED = (
    "[(n)<-[:HAS_WIKI]-(m) | CASE"
    " WHEN m:Company THEN 'company:' + m.gmr_id"
    " WHEN m:Authority THEN 'authority:' + m.authority_id"
    " WHEN m:InvestmentFund THEN 'fund:' + m.gmr_id"
    " WHEN m:Disclosure AND m.system = 'eu-lobbying' THEN 'eu_lobbying:' + m.disclosure_id"
    " END]")

_SAME_AS_EXPR = {
    "Company": "'company:' + m.gmr_id",
    "Authority": "'authority:' + m.authority_id",
}


def importance(counts: Iterable[int]) -> float:
    """Σ ln(1 + count) — the breadth of an entity's relationships."""
    return sum(math.log1p(c) for c in counts if c > 0)


def page_query(spec: NodeSpec) -> str:
    """One page of nodes of ``spec``, ordered by key, with per-type counts."""
    counts = ",\n       ".join(
        f"COUNT {{ (n)-[:{t}]-() }} AS c{i}" for i, t in enumerate(RANK_TYPES))
    if spec.same_as:
        expr = " WHEN ".join(
            f"m:{label} THEN {e}" for label, e in _SAME_AS_EXPR.items())
        # Company and Authority join across the labels too: a public
        # body the Recovery Fund lists as a :Company is SAME_AS its TED
        # :Authority (fontem/gitops#765), and the two are one result.
        labels = " OR ".join(f"m:{label}" for label in _SAME_AS_EXPR)
        same_as = (f"[(n)-[:SAME_AS]-(m) WHERE {labels} | "
                   f"CASE WHEN {expr} END] AS same_as")
    else:
        same_as = "[] AS same_as"
    extra = f"coalesce({spec.extra}, 0)" if spec.extra else "0"
    nuts = spec.nuts or "null"
    linked = _WIKI_LINKED if spec.wikidata else "[]"
    return (
        f"MATCH (n:{spec.label}) WHERE {spec.where}n.{spec.key} > $after\n"
        f"WITH n ORDER BY n.{spec.key} LIMIT $page\n"
        f"RETURN n.{spec.key} AS id,\n       {counts},\n       {extra} AS cx,\n"
        f"       {nuts} AS nuts,\n       {linked} AS linked,\n       {same_as}"
    )


class UnionFind:
    """Components of the SAME_AS graph, by entity key ("company:<id>")."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        parent = self._parent
        root = x
        while parent.get(root, root) != root:
            root = parent[root]
        while parent.get(x, x) != root:  # path compression
            parent[x], x = root, parent[x]
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        # The smaller key is the root, so a cluster's id is stable: the
        # least key among its members, whatever order the edges came in.
        if rb < ra:
            ra, rb = rb, ra
        self._parent[rb] = ra
        self._parent.setdefault(ra, ra)

    def clusters(self) -> Iterator[tuple[str, str]]:
        """(member key, cluster id) for every member of a cluster of two or more."""
        for key in list(self._parent):
            yield key, self.find(key)


# ── Postgres ──────────────────────────────────────────────────────────


def _dsn() -> str:
    dsn = os.environ.get("SEARCH_DATABASE_URL") or os.environ.get("EVENTS_DATABASE_URL")
    if not dsn:
        raise SystemExit("SEARCH_DATABASE_URL / EVENTS_DATABASE_URL is not set")
    return (dsn.replace("postgresql+asyncpg://", "postgresql://")
               .replace("postgresql+psycopg://", "postgresql://"))


def _require_schema(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute("""SELECT to_regclass('search.entity_lex') IS NOT NULL,
                              EXISTS (SELECT 1 FROM pg_trigger
                                       WHERE tgname = 'entity_lex_sync'
                                         AND tgrelid = to_regclass('search.entity_embeddings'))""")
        table, trigger = cur.fetchone()
    if not (table and trigger):
        raise SystemExit(
            "search.entity_lex or its trigger is missing — the fontem-api search-migrate "
            "hook has not run with searchMigrate.lex on in this environment")


#: The indexes the lexical branch needs. Built after the backfill: filling
#: a table through two GIN indexes is several times slower than indexing
#: it once filled.
LEX_INDEXES = {
    "entity_lex_name": "ON search.entity_lex USING gin (name_lex)",
    "entity_lex_name_i18n": "ON search.entity_lex USING gin (name_lex_i18n)",
}

_BACKFILL_SQL = """
INSERT INTO search.entity_lex
    (entity_type, entity_id, name_lex, name_lex_i18n,
     country, event_date, nuts, sector, value_eur, dedupe_key)
SELECT entity_type, entity_id, name_lex, name_lex_i18n,
       country, event_date, nuts, sector, search.value_eur_of(meta),
       search.dedupe_key_of(entity_type, name_lex, meta)
FROM search.entity_embeddings
WHERE ctid >= %s::tid AND ctid < %s::tid
ON CONFLICT (entity_type, entity_id) DO NOTHING
"""


def backfill(dsn: str, chunk_blocks: int, max_minutes: float) -> bool:
    """Copy the rows that predate the trigger. True once finished.

    Block ranges of the big table, each its own transaction, resumable:
    the next block is recorded after each chunk. A row the sink writes
    meanwhile goes through the trigger, so a chunk never overwrites
    anything (ON CONFLICT DO NOTHING) — what the trigger wrote is newer.
    """
    started = time.monotonic()
    with psycopg.connect(dsn) as conn:
        _require_schema(conn)
        done = _get_state(conn, "backfill")
        if done and done.get("done_at"):
            logger.info("backfill: already done at %s", done["done_at"])
            return True
        progress = _get_state(conn, "backfill_progress") or {}
        with conn.cursor() as cur:
            cur.execute("""SELECT pg_relation_size('search.entity_embeddings')
                                  / current_setting('block_size')::bigint""")
            total = int(cur.fetchone()[0])
        block = int(progress.get("next_block", 0))
        rows = int(progress.get("rows", 0))
        conn.commit()
        logger.info("backfill: blocks %d..%d of the big table", block, total)
        while block < total:
            if (time.monotonic() - started) / 60 > max_minutes:
                logger.info("backfill: time budget spent at block %d/%d; resuming next run",
                            block, total)
                return False
            end = min(block + chunk_blocks, total)
            with conn.cursor() as cur:
                cur.execute(_BACKFILL_SQL, (f"({block},0)", f"({end},0)"))
                rows += cur.rowcount or 0
            block = end
            _set_state(conn, "backfill_progress",
                       {"next_block": block, "total_blocks": total, "rows": rows})
            conn.commit()
            logger.info("backfill: %d/%d blocks, %d rows copied", block, total, rows)
    ensure_indexes(dsn)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM search.entity_lex")
            n = int(cur.fetchone()[0])
        _set_state(conn, "backfill", {"done_at": _now_iso(), "rows": n, "blocks": total})
    logger.info("backfill: done, %d rows in search.entity_lex", n)
    return True


def _index_valid(cur, name: str) -> bool | None:
    """Whether index search.<name> is valid; None when there is none."""
    cur.execute(
        """SELECT i.indisvalid FROM pg_index i
             JOIN pg_class c ON c.oid = i.indexrelid
             JOIN pg_namespace s ON s.oid = c.relnamespace
            WHERE s.nspname = 'search' AND c.relname = %s""", (name,))
    row = cur.fetchone()
    return bool(row[0]) if row else None


def ensure_indexes(dsn: str) -> None:
    """Build the GIN indexes concurrently; rebuild one a failed build left invalid."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            for name, definition in LEX_INDEXES.items():
                valid = _index_valid(cur, name)
                if valid:
                    continue
                if valid is False:
                    logger.warning("index search.%s is invalid; rebuilding", name)
                    cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS search.{name}")
                logger.info("building index search.%s", name)
                cur.execute("SET maintenance_work_mem = '512MB'")
                cur.execute(f"CREATE INDEX CONCURRENTLY {name} {definition}")


def prewarm(dsn: str) -> int:
    """Read the thin table and its indexes into the OS page cache.

    Best effort: the lexical branch is fast only while they are cached (a
    common word's matches are scattered, about a page each), and after a
    night of loaders reading other tables they may not be. Returns blocks
    read; 0 when pg_prewarm is not installed.
    """
    rels = ["search.entity_lex", *(f"search.{name}" for name in LEX_INDEXES)]
    blocks = 0
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            for rel in rels:
                row = conn.execute("SELECT pg_prewarm(%s::regclass, 'read')", (rel,)).fetchone()
                blocks += int(row[0] or 0)
    except psycopg.Error as exc:
        logger.warning("prewarm skipped: %s", exc)
        return 0
    logger.info("prewarm: %d blocks of the thin table and its indexes read", blocks)
    return blocks


# ── A vector index per type ───────────────────────────────────────────

#: A type under this share of the vector table gets an HNSW index of its own.
#: Filtered to one type, the vector branch has nothing else to walk: the
#: shared index's nearest neighbours are nearly all of other types, so the
#: planner reads every row of the type from the big table and sorts them.
#: Prod, 2026-11-20: legislation (216k rows) 1.5 s warm, eu_lobbying (19k)
#: 2.6 s cold, against 0.2 s for a search of every type. With an index of its
#: own the branch reads a few hundred index pages instead. Companies and
#: contracts, most of the table, are served well by the shared index.
TYPE_INDEX_MAX_SHARE = 0.10
#: No build starts after this many minutes of the step; the next run carries
#: on. A build reads the whole big table twice (concurrently): minutes on prod.
TYPE_INDEX_BUDGET_MIN = 60.0
#: Entity types are the sink's own names; anything else gets no index name.
_TYPE_NAME = re.compile(r"[a-z][a-z0-9_]{0,40}")


def type_index_name(entity_type: str) -> str:
    return f"entity_embeddings_hnsw_{entity_type}"


def small_types(conn: psycopg.Connection) -> list[str]:
    """The types under TYPE_INDEX_MAX_SHARE of the rows, by the thin table."""
    rows = conn.execute(
        "SELECT entity_type, count(*) FROM search.entity_lex GROUP BY entity_type").fetchall()
    total = sum(n for _, n in rows)
    return sorted(t for t, n in rows
                  if total and n / total < TYPE_INDEX_MAX_SHARE and _TYPE_NAME.fullmatch(t))


def ensure_type_indexes(dsn: str, budget_min: float = TYPE_INDEX_BUDGET_MIN) -> dict:
    """Build the missing per-type vector indexes concurrently, within a budget.

    The router needs no change: its ``entity_type = ANY(types)`` with one
    type implies the index's predicate, and the planner takes it (checked in
    tests/test_search_lex_pg.py). An index a failed build left invalid is
    dropped and built again. The type column's statistics are refreshed
    every run, so the planner sees each type's size. Recorded in
    search.lex_state ``type_indexes``.
    """
    started = time.monotonic()
    built: list[dict] = []
    waiting: list[str] = []
    with psycopg.connect(dsn, autocommit=True) as conn:
        types = small_types(conn)
        with conn.cursor() as cur:
            for etype in types:
                name = type_index_name(etype)
                valid = _index_valid(cur, name)
                if valid:
                    continue
                if (time.monotonic() - started) / 60 > budget_min:
                    waiting.append(etype)
                    continue
                if valid is False:
                    logger.warning("index search.%s is invalid; rebuilding", name)
                    cur.execute(sql.SQL("DROP INDEX CONCURRENTLY IF EXISTS search.{}")
                                .format(sql.Identifier(name)))
                logger.info("building index search.%s", name)
                t0 = time.monotonic()
                cur.execute("SET maintenance_work_mem = '512MB'")
                cur.execute(sql.SQL(
                    "CREATE INDEX CONCURRENTLY {} ON search.entity_embeddings "
                    "USING hnsw (embedding vector_cosine_ops) WHERE entity_type = {}"
                ).format(sql.Identifier(name), sql.Literal(etype)))
                built.append({"type": etype, "seconds": round(time.monotonic() - t0, 1)})
            # The planner picks a type's index only if it knows the type is
            # big enough to need it. Rows a job adds in bulk (the first fill
            # of legal acts, 216k on prod in a day) stay under autovacuum's
            # 10% threshold, and the statistics went on saying one row:
            # shared and prod, 2026-11-20, legislation and wikidata estimated
            # at 1 row and read through the btree after their indexes were
            # built. A sample of the one column, every run: seconds.
            # SKIP_LOCKED: an ANALYZE that waits for a running autovacuum
            # cancels it, and vacuuming the big table takes hours (shared,
            # 2026-12-06 03:07: this cancelled one). Skipped, the statistics
            # come from the vacuum when it also analyzes, or the next run.
            for table in ("entity_embeddings", "entity_lex"):
                cur.execute(sql.SQL("ANALYZE (SKIP_LOCKED) search.{} (entity_type)")
                            .format(sql.Identifier(table)))
        state = {"computed_at": _now_iso(), "types": types, "built": built, "waiting": waiting}
        _set_state(conn, "type_indexes", state)
    logger.info("type indexes: %d types, built %s, waiting %s",
                len(types), [b["type"] for b in built], waiting)
    return state


# ── Ranks ─────────────────────────────────────────────────────────────

#: One column per relationship type, and cx for a spec's extra score.
_COUNT_COLS = [f"c{i}" for i in range(len(RANK_TYPES))] + ["cx"]


def _stage_ddl() -> list[str]:
    cols = ", ".join(f"{c} integer NOT NULL" for c in _COUNT_COLS)
    return [
        "DROP TABLE IF EXISTS search.rank_stage, search.rank_cluster, search.rank_nuts",
        f"CREATE UNLOGGED TABLE search.rank_stage (entity_type text NOT NULL, "
        f"entity_id text NOT NULL, {cols})",
        "CREATE UNLOGGED TABLE search.rank_cluster (entity_type text NOT NULL, "
        "entity_id text NOT NULL, cluster_id text NOT NULL)",
        "CREATE UNLOGGED TABLE search.rank_nuts (entity_type text NOT NULL, "
        "entity_id text NOT NULL, nuts text NOT NULL)",
    ]


# One parameter per thing a page of nodes feeds: the staging connection, the
# SAME_AS components, and the Wikidata links joined after every type is read.
# pylint: disable-next=too-many-arguments,too-many-positional-arguments,too-many-locals
def _stage_spec(driver, conn: psycopg.Connection, spec: NodeSpec, page: int,
                uf: UnionFind, wiki: dict[str, list[str]] | None = None) -> int:
    """Stage one node type's counts, page by page; returns rows staged."""
    query = page_query(spec)
    after, staged, n_nodes = "", 0, 0
    while True:
        with driver.session(default_access_mode=READ_ACCESS) as session:
            records = list(session.run(query, after=after, page=page))
        if not records:
            break
        batch, regions = [], []
        for rec in records:
            counts = [max(int(rec[c] or 0), 0) for c in _COUNT_COLS]
            if any(counts):
                batch.append((spec.entity_type, rec["id"], *counts))
            if rec["nuts"]:
                regions.append((spec.entity_type, rec["id"], rec["nuts"]))
            if spec.wikidata and wiki is not None:
                wiki[f"{spec.entity_type}:{rec['id']}"] = [k for k in rec["linked"] if k]
            for other in rec["same_as"]:
                if other:
                    uf.union(f"{spec.entity_type}:{rec['id']}", other)
        _copy(conn, "search.rank_stage", ["entity_type", "entity_id", *_COUNT_COLS], batch)
        _copy(conn, "search.rank_nuts", ["entity_type", "entity_id", "nuts"], regions)
        conn.commit()
        staged += len(batch)
        n_nodes += len(records)
        after = records[-1]["id"]
        if len(records) < page:
            break
    logger.info("ranks: %s — %d nodes read, %d with links", spec.entity_type, n_nodes, staged)
    return staged


def graph_pass(driver, conn: psycopg.Connection, page: int,
               specs: Iterable[NodeSpec] = SPECS) -> tuple[int, UnionFind]:
    """Stage every searchable node's counts; collect SAME_AS into components."""
    uf = UnionFind()
    wiki: dict[str, list[str]] = {}
    staged = sum(_stage_spec(driver, conn, spec, page, uf, wiki) for spec in specs)
    join_wikidata(uf, wiki)
    return staged, uf


def join_wikidata(uf: UnionFind, wiki: dict[str, list[str]]) -> int:
    """Put each Wikidata item in the cluster of the entity it describes.

    Only where that is one entity — its records may be several, if SAME_AS
    already joins them. An item linked from two entities SAME_AS does not
    join (a group and its subsidiary) stays a result of its own: joining it
    to both would make them one search result, which is exactly the merge
    the consolidator refuses to make. Returns the items joined.
    """
    joined = 0
    for item, linked in wiki.items():
        if linked and len({uf.find(k) for k in linked}) == 1:
            uf.union(item, linked[0])
            joined += 1
    return joined


def _score_sql() -> list[str]:
    """Temp tables with every row whose rank, cluster or region changes, in
    key order (``rank_change``). Reads search.entity_lex and locks nothing."""
    sums = ", ".join(f"sum({c}) AS {c}" for c in _COUNT_COLS)
    own = " + ".join(f"ln(1 + s.{c})" for c in _COUNT_COLS)
    cluster = " + ".join(f"ln(1 + a.{c})" for c in _COUNT_COLS)
    zero = ", ".join(f"0 AS {c}" for c in _COUNT_COLS)
    staged_cols = ", ".join(f"s.{c}" for c in _COUNT_COLS)
    return [
        "DROP TABLE IF EXISTS pg_temp.rank_member, pg_temp.rank_cluster_sum,"
        " pg_temp.rank_new, pg_temp.rank_change",
        # Every ranked entity: those with counts, and cluster members without.
        f"""CREATE TEMP TABLE rank_member AS
            SELECT s.entity_type, s.entity_id, c.cluster_id, {staged_cols}
            FROM search.rank_stage s
            LEFT JOIN search.rank_cluster c USING (entity_type, entity_id)
            UNION ALL
            SELECT c.entity_type, c.entity_id, c.cluster_id, {zero}
            FROM search.rank_cluster c
            WHERE NOT EXISTS (SELECT 1 FROM search.rank_stage s
                               WHERE s.entity_type = c.entity_type
                                 AND s.entity_id = c.entity_id)""",
        f"""CREATE TEMP TABLE rank_cluster_sum AS
            SELECT cluster_id, {sums}
            FROM rank_member WHERE cluster_id IS NOT NULL GROUP BY cluster_id""",
        f"""CREATE TEMP TABLE rank_new AS
            SELECT s.entity_type, s.entity_id, s.cluster_id,
                   ({own})::real AS member_importance,
                   (CASE WHEN s.cluster_id IS NULL THEN {own}
                         ELSE {cluster} END)::real AS importance
            FROM rank_member s
            LEFT JOIN rank_cluster_sum a ON a.cluster_id = s.cluster_id""",
        "CREATE INDEX ON rank_new (entity_type, entity_id)",
        "ANALYZE rank_new",
        # Contracts rank by value. Anything else ranks by its relationships,
        # at 0 when it has lost them all since the last run. nuts is the
        # region the graph knows; where it knows none the row keeps its own.
        f"""CREATE TEMP TABLE rank_change AS
            SELECT row_number() OVER (ORDER BY l.entity_type, l.entity_id) AS n,
                   l.entity_type, l.entity_id,
                   w.importance, w.member_importance, w.cluster_id, r.nuts
              FROM search.entity_lex l
              LEFT JOIN rank_new g
                ON g.entity_type = l.entity_type AND g.entity_id = l.entity_id
              LEFT JOIN search.rank_nuts r
                ON r.entity_type = l.entity_type AND r.entity_id = l.entity_id
             CROSS JOIN LATERAL (
                   SELECT coalesce(ln(1 + least(greatest(l.value_eur, 0), {CONTRACT_VALUE_CAP})
                                          / {CONTRACT_VALUE_UNIT}), 0)::real AS by_value) v
             CROSS JOIN LATERAL (
                   SELECT CASE WHEN l.entity_type = 'contract' THEN v.by_value
                               ELSE coalesce(g.importance, 0) END AS importance,
                          CASE WHEN l.entity_type = 'contract' THEN v.by_value
                               ELSE coalesce(g.member_importance, 0) END AS member_importance,
                          CASE WHEN l.entity_type = 'contract' THEN l.cluster_id
                               ELSE g.cluster_id END AS cluster_id) w
             WHERE (l.importance, l.member_importance, l.cluster_id, l.nuts)
                   IS DISTINCT FROM
                   (w.importance, w.member_importance, w.cluster_id, coalesce(r.nuts, l.nuts))""",
        "ALTER TABLE rank_change ADD PRIMARY KEY (n)",
        "ANALYZE rank_change",
    ]


#: Writes the changes numbered $ns whose rows nobody else holds, and
#: returns their numbers. Rows the embedding sink is writing are passed over,
#: not waited for.
_APPLY_CHUNK_SQL = """
WITH free AS MATERIALIZED (
  SELECT c.n
    FROM rank_change c
    JOIN search.entity_lex l
      ON l.entity_type = c.entity_type AND l.entity_id = c.entity_id
   WHERE c.n = ANY(%(ns)s)
     FOR NO KEY UPDATE OF l SKIP LOCKED
)
UPDATE search.entity_lex l
   SET importance = c.importance, member_importance = c.member_importance,
       cluster_id = c.cluster_id, nuts = coalesce(c.nuts, l.nuts)
  FROM rank_change c
  JOIN free ON free.n = c.n
 WHERE l.entity_type = c.entity_type AND l.entity_id = c.entity_id
RETURNING c.n"""


def _stage(conn: psycopg.Connection, driver, page: int) -> tuple[int, list[tuple]]:
    """Fresh staging tables, filled from the graph. Returns (staged, cluster members)."""
    with conn.cursor() as cur:
        for stmt in _stage_ddl():
            cur.execute(stmt)
    conn.commit()
    staged, uf = graph_pass(driver, conn, page)
    members = [(*key.split(":", 1), cluster) for key, cluster in uf.clusters()]
    _copy(conn, "search.rank_cluster", ["entity_type", "entity_id", "cluster_id"], members)
    conn.commit()
    return staged, members


def _apply_pass(conn: psycopg.Connection, numbers: Sequence[int]) -> list[int]:
    """Write these changes a range at a time, each committed. Returns the
    ones whose row another writer held."""
    held: list[int] = []
    for i in range(0, len(numbers), _APPLY_CHUNK):
        ns = list(numbers[i:i + _APPLY_CHUNK])
        with conn.cursor() as cur:
            cur.execute(_APPLY_CHUNK_SQL, {"ns": ns})
            written = {r[0] for r in cur.fetchall()}
        conn.commit()
        held.extend(n for n in ns if n not in written)
    return held


def _apply(conn: psycopg.Connection) -> int:
    """Score from the staging tables into search.entity_lex. Returns rows changed.

    The changes are worked out first, without a lock, then written a few
    thousand rows at a time, each range its own transaction that waits for
    nobody. The embedding sink writes the same rows (its trigger keeps
    entity_lex in step), in the order its events came, and holds a batch's
    for up to minutes. One UPDATE over the whole table deadlocked with it
    three nights running (2026-12-10 to 12-12). A row it holds is passed over
    and tried again at the end; one still held then, or deleted meanwhile,
    is the next run's. While this runs a search sees some ranks from this run
    and some from the last.
    """
    with conn.cursor() as cur:
        for stmt in _score_sql():
            cur.execute(stmt)
        cur.execute("SELECT count(*) FROM rank_change")
        total = cur.fetchone()[0]
    conn.commit()
    held = _apply_pass(conn, range(1, total + 1))
    for _ in range(_HELD_TRIES):
        if not held:
            break
        logger.info("ranks: %d of %d rows held by another writer; trying them again",
                    len(held), total)
        time.sleep(_HELD_WAIT_S)
        held = _apply_pass(conn, held)
    if held:
        logger.warning("ranks: %d of %d rows left for the next run", len(held), total)
    return total - len(held)


def ranks(dsn: str, page: int) -> dict:
    """Compute and apply the ranks; returns what lex_state['ranks'] records."""
    started = time.monotonic()
    driver = GraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]),
    )
    try:
        with psycopg.connect(dsn) as conn:
            _require_schema(conn)
            staged, members = _stage(conn, driver, page)
            # The state that dates the scores is written after the last of them.
            state = {
                "rows_changed": _apply(conn),
                "computed_at": _now_iso(),
                "entities_with_links": staged,
                "cluster_members": len(members),
                "clusters": len({c for _, _, c in members}),
                "duration_s": round(time.monotonic() - started, 1),
            }
            _set_state(conn, "ranks", state)
            conn.commit()
            with conn.cursor() as cur:
                cur.execute("DROP TABLE IF EXISTS search.rank_stage, search.rank_cluster,"
                            " search.rank_nuts")
            conn.commit()
    finally:
        driver.close()
    return state


def sitemaps(dsn: str) -> dict:
    """Re-pick the sitemap lists from the current ranks; returns the state."""
    started = time.monotonic()
    with psycopg.connect(dsn) as conn:
        counts = sitemap_lists.rebuild(conn)
        state = {
            "computed_at": _now_iso(),
            "entries": counts,
            "duration_s": round(time.monotonic() - started, 1),
        }
        _set_state(conn, "sitemaps", state)
        conn.commit()
    return state


def _args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--backfill-only", action="store_true")
    parser.add_argument("--type-indexes-only", action="store_true",
                        help="only build the missing per-type vector indexes")
    parser.add_argument("--ranks-only", action="store_true")
    parser.add_argument("--sitemaps-only", action="store_true",
                        help="re-pick the sitemap lists from the ranks already stored")
    parser.add_argument("--figures-only", action="store_true",
                        help="recount the result cards' contract figures and nothing else")
    parser.add_argument("--countries-only", action="store_true",
                        help="rebuild the country pages' public contracts and nothing else")
    parser.add_argument("--figures-page", type=int, default=FIGURES_PAGE,
                        help="graph nodes read per figures transaction")
    parser.add_argument("--chunk-blocks", type=int, default=20_000,
                        help="big-table blocks copied per backfill transaction")
    parser.add_argument("--max-backfill-minutes", type=float, default=120.0,
                        help="stop the backfill here and resume on the next run")
    parser.add_argument("--page", type=int, default=20_000,
                        help="graph nodes read per transaction")
    return parser.parse_args(argv)


def _single_step(args: argparse.Namespace, dsn: str) -> str | None:
    """The one step an ``--*-only`` flag asks for, run; its summary, or
    None when no such flag was given."""
    if args.sitemaps_only:
        state = sitemaps(dsn)
        return f"sitemaps: {state['entries']} in {state['duration_s']} s"
    if args.figures_only:
        return figures_summary(figures(dsn, args.figures_page))
    if args.countries_only:
        return countries_summary(countries(dsn))
    if args.type_indexes_only:
        built = ensure_type_indexes(dsn)
        return f"type indexes: built {len(built['built'])}, waiting {len(built['waiting'])}"
    return None


def _after_ranks(dsn: str, args: argparse.Namespace) -> tuple[str, list[str]]:
    """Everything a run does once the ranks are in: what it did, and what
    failed. A failed step fails the run at the end; the steps after it
    still run."""
    done, failed = "", []
    # The figures sum over the clusters the ranks just wrote.
    try:
        done += "; " + figures_summary(figures(dsn, args.figures_page))
    except (psycopg.Error, Neo4jError, DriverError) as exc:
        failed.append(f"figures FAILED: {str(exc)[:200]}")
        logger.error("figures: %s", exc)
    # The largest buyers are read from the figures.
    try:
        done += "; " + countries_summary(countries(dsn))
    except (psycopg.Error, Neo4jError, DriverError) as exc:
        failed.append(f"countries FAILED: {str(exc)[:200]}")
        logger.error("countries: %s", exc)
    # Before the prewarm: a build reads the whole big table, which pushes
    # the thin table out of the page cache the prewarm fills.
    try:
        built = ensure_type_indexes(dsn)
        done += f"; type indexes: built {len(built['built'])}, waiting {len(built['waiting'])}"
    except psycopg.Error as exc:
        failed.append(f"type indexes FAILED: {str(exc)[:200]}")
        logger.error("type indexes: %s", exc)
    prewarm(dsn)
    # After the prewarm: the one pass reads the whole thin table, which is
    # cheap only while it is cached.
    picked = sitemaps(dsn)
    done += f"; sitemaps: {sum(picked['entries'].values())} pages"
    return done, failed


def main(argv: list[str] | None = None) -> int:
    global LAST_SUMMARY  # pylint: disable=global-statement
    args = _args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    dsn = _dsn()

    single = _single_step(args, dsn)
    if single is not None:
        LAST_SUMMARY = single
        logger.info(LAST_SUMMARY)
        return 0

    done = True
    if not args.ranks_only:
        done = backfill(dsn, args.chunk_blocks, args.max_backfill_minutes)
    if args.backfill_only:
        if done:
            prewarm(dsn)
        LAST_SUMMARY = f"backfill {'done' if done else 'in progress'}"
        return 0
    if not done:
        # Ranks only make sense over the whole table; the next run finishes
        # the backfill first.
        LAST_SUMMARY = "backfill in progress; ranks wait for it"
        return 0
    state = ranks(dsn, args.page)
    rest, failed = _after_ranks(dsn, args)
    LAST_SUMMARY = (f"ranks: {state['entities_with_links']} linked entities, "
                    f"{state['clusters']} clusters, {state['rows_changed']} rows changed "
                    f"in {state['duration_s']} s") + rest
    logger.info(LAST_SUMMARY)
    if failed:
        LAST_SUMMARY += "; " + "; ".join(failed)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
