"""How much each entity matters, and what is listed by it.

Nightly (deployment-etl/templates/cronjob-entity-ranks.yaml), from the graph:

1. **Ranks.** For every company, public body, cohesion grant and lobbyist,
   count its relationships by type and score

       importance = Σ over types of ln(1 + count)

   so breadth beats volume: being awarded contracts AND listed AND part of a
   group outranks 47,000 listings of one kind. Bookkeeping edges — LOCATED_IN,
   SAME_AS, SAME_AS_CANDIDATE, NOT_SAME_AS — do not count. Records joined by
   SAME_AS are one entity: their counts are summed into the cluster's
   importance, which every member carries, and their own score
   (member_importance) picks the record that stands for them. Rebuilt whole
   into ``search.entity_rank`` each night and swapped in.

2. **Figures.** The contracts each company won and each public body awarded,
   and their value, for the result cards: src/etl/entity_figures.py, over the
   clusters the ranks just wrote.

3. **Countries.** What each country's public buyers awarded, per year and per
   register, for its country page: src/etl/country_contracts.py.

4. **Sitemaps.** The entity pages each sitemap shard advertises, picked by
   rank into ``search.sitemap_entry`` (src/data/sitemap_lists.py), and the
   contracts by value.

The search does not read any of it but the figures: it ranks by the graph's
live relationship counts (src/search/graph.py).

Reads the graph read-only, in pages of nodes ordered by their key, each page
one short transaction (prod's transaction timeout is 90 s).

Usage:
    python -m src.etl.entity_ranks                  # everything
    python -m src.etl.entity_ranks --only ranks     # or figures, countries, sitemaps
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import sys
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Iterator

import psycopg
from neo4j import GraphDatabase, READ_ACCESS
from neo4j.exceptions import DriverError, Neo4jError

from src.data import sitemap_lists
from src.etl.country_contracts import countries, countries_summary
from src.etl.entity_figures import FIGURES_PAGE, figures, figures_summary
from src.etl.rank_store import copy_rows, ensure_tables, now_iso, set_state

logger = logging.getLogger(__name__)

#: Relationship types that say something about an entity's place in the
#: world. Everything else is bookkeeping (LOCATED_IN, the SAME_AS family) or
#: never touches a ranked node.
RANK_TYPES: tuple[str, ...] = (
    "AWARDED_TO", "AWARDED", "BID_ON", "LISTED_AS", "SUBSIDIARY_OF",
    "REPORTED", "FILED_BY", "SANCTIONED", "HAS_WIKI", "UNDER_PROGRAMME",
    # National registers (Zucman Z2): who owns a company, who sits on its board.
    "OWNS", "DIRECTS", "DIRECTOR_OF",
)

LAST_SUMMARY: str | None = None


@dataclass(frozen=True)
class NodeSpec:
    """How one ranked kind is found in the graph."""
    entity_type: str
    label: str
    key: str
    where: str = ""        # extra filter, e.g. on Disclosure.system
    country: str = "n.country"
    same_as: bool = False  # SAME_AS joins records of this kind
    #: Listed whole, with or without a relationship (the lobbyists' sitemap).
    every: bool = False


SPECS: tuple[NodeSpec, ...] = (
    NodeSpec("company", "Company", "gmr_id", same_as=True),
    NodeSpec("authority", "Authority", "authority_id", same_as=True),
    NodeSpec("eu_cohesion", "Disclosure", "disclosure_id", "n.system = 'eu-cohesion' AND ",
             country="n.detail_country"),
    NodeSpec("eu_lobbying", "Disclosure", "disclosure_id", "n.system = 'eu-lobbying' AND ",
             country="n.detail_country_iso", every=True),
)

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
        # :Authority (fontem/gitops#765), and the two are one entity.
        labels = " OR ".join(f"m:{label}" for label in _SAME_AS_EXPR)
        same_as = (f"[(n)-[:SAME_AS]-(m) WHERE {labels} | "
                   f"CASE WHEN {expr} END] AS same_as")
    else:
        same_as = "[] AS same_as"
    return (
        f"MATCH (n:{spec.label}) WHERE {spec.where}n.{spec.key} > $after\n"
        f"WITH n ORDER BY n.{spec.key} LIMIT $page\n"
        f"RETURN n.{spec.key} AS id, {spec.country} AS country,\n       {counts},\n"
        f"       {same_as}"
    )


class UnionFind:
    """Components of the SAME_AS graph, by entity key ("company:<id>")."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        """The component ``x`` is in, by its least key."""
        parent = self._parent
        root = x
        while parent.get(root, root) != root:
            root = parent[root]
        while parent.get(x, x) != root:  # path compression
            parent[x], x = root, parent[x]
        return root

    def union(self, a: str, b: str) -> None:
        """Join the components of ``a`` and ``b``."""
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


# ── Ranks ─────────────────────────────────────────────────────────────

#: One column per relationship type.
_COUNTS = [f"c{i}" for i in range(len(RANK_TYPES))]

_STAGE_DDL = (
    "DROP TABLE IF EXISTS search.rank_stage, search.rank_cluster, search.entity_rank_new",
    "CREATE UNLOGGED TABLE search.rank_stage (entity_type text NOT NULL, entity_id text NOT NULL, "
    "country text, " + ", ".join(f"{c} integer NOT NULL" for c in _COUNTS) + ")",
    "CREATE UNLOGGED TABLE search.rank_cluster (entity_type text NOT NULL, "
    "entity_id text NOT NULL, cluster_id text NOT NULL)",
)


def _ranked_rows(spec: NodeSpec, records: list, uf: UnionFind) -> list[tuple]:
    """The rows to stage of one page; what SAME_AS joins goes into ``uf``."""
    rows = []
    for rec in records:
        counts = [max(int(rec[c] or 0), 0) for c in _COUNTS]
        joined = [other for other in rec["same_as"] if other]
        # A cluster's member without a link of its own has its cluster's.
        if any(counts) or joined or spec.every:
            rows.append((spec.entity_type, rec["id"], rec["country"], *counts))
        for other in joined:
            uf.union(f"{spec.entity_type}:{rec['id']}", other)
    return rows


def _stage_spec(driver, conn: psycopg.Connection, spec: NodeSpec, page: int,
                uf: UnionFind) -> int:
    """Stage one kind's counts, page by page; returns rows staged."""
    query = page_query(spec)
    after, staged, n_nodes = "", 0, 0
    while True:
        with driver.session(default_access_mode=READ_ACCESS) as session:
            records = list(session.run(query, after=after, page=page))
        if not records:
            break
        batch = _ranked_rows(spec, records, uf)
        copy_rows(conn, "search.rank_stage", ["entity_type", "entity_id", "country", *_COUNTS],
                  batch)
        conn.commit()
        staged += len(batch)
        n_nodes += len(records)
        after = records[-1]["id"]
        if len(records) < page:
            break
    logger.info("ranks: %s — %d nodes read, %d ranked", spec.entity_type, n_nodes, staged)
    return staged


def _rank_sql() -> tuple[str, ...]:
    """The staged counts scored into a new table, and the new for the old."""
    def score(row: str) -> str:
        return " + ".join(f"ln(1 + {row}.{c})" for c in _COUNTS)
    return (
        f"""CREATE TABLE search.entity_rank_new AS
            WITH member AS (
              SELECT s.*, c.cluster_id
                FROM search.rank_stage s
                LEFT JOIN search.rank_cluster c USING (entity_type, entity_id)
            ), cluster AS (
              SELECT cluster_id, {", ".join(f"sum({c}) AS {c}" for c in _COUNTS)}
                FROM member WHERE cluster_id IS NOT NULL GROUP BY cluster_id
            )
            SELECT m.entity_type, m.entity_id, m.country, m.cluster_id,
                   ({score("m")})::real AS member_importance,
                   (CASE WHEN m.cluster_id IS NULL THEN {score("m")}
                         ELSE {score("c")} END)::real AS importance
              FROM member m
              LEFT JOIN cluster c ON c.cluster_id = m.cluster_id""",
        "ALTER TABLE search.entity_rank_new ADD PRIMARY KEY (entity_type, entity_id)",
        "CREATE INDEX ON search.entity_rank_new (cluster_id) WHERE cluster_id IS NOT NULL",
        "ANALYZE search.entity_rank_new",
        "DROP TABLE IF EXISTS search.entity_rank",
        "ALTER TABLE search.entity_rank_new RENAME TO entity_rank",
        "DROP TABLE search.rank_stage, search.rank_cluster",
    )


def rank(conn: psycopg.Connection, driver, page: int) -> dict:
    """Rank every entity into search.entity_rank; returns the state recorded."""
    started = time.monotonic()
    for statement in _STAGE_DDL:
        conn.execute(statement)
    conn.commit()
    uf = UnionFind()
    staged = sum(_stage_spec(driver, conn, spec, page, uf) for spec in SPECS)
    members = [(*key.split(":", 1), cluster) for key, cluster in uf.clusters()]
    copy_rows(conn, "search.rank_cluster", ["entity_type", "entity_id", "cluster_id"], members)
    for statement in _rank_sql():
        conn.execute(statement)
    state = {
        "computed_at": now_iso(), "entities": staged, "cluster_members": len(members),
        "clusters": len({cluster for _, _, cluster in members}),
        "duration_s": round(time.monotonic() - started, 1),
    }
    # The ranks and the state that dates them land together.
    set_state(conn, "ranks", state)
    conn.commit()
    return state


# ── The run ───────────────────────────────────────────────────────────

def _dsn() -> str:
    dsn = sitemap_lists.dsn()
    if not dsn:
        raise SystemExit("SEARCH_DATABASE_URL / EVENTS_DATABASE_URL is not set")
    return dsn


def _ranks_step(conn, driver, page: int) -> str:
    state = rank(conn, driver, page)
    return (f"ranks: {state['entities']} entities, {state['clusters']} clusters "
            f"in {state['duration_s']} s")


def _sitemaps_step(conn, driver, _page: int) -> str:
    started = time.monotonic()
    entries = sitemap_lists.rebuild(conn, driver)
    set_state(conn, "sitemaps", {"computed_at": now_iso(), "entries": entries,
                                 "duration_s": round(time.monotonic() - started, 1)})
    conn.commit()
    return f"sitemaps: {sum(entries.values())} pages"


#: In order: the figures sum over the ranks' clusters, the largest buyers are
#: read from the figures.
STEPS: dict[str, Callable[..., str]] = {
    "ranks": _ranks_step,
    "figures": lambda conn, driver, _page: figures_summary(figures(conn, driver, FIGURES_PAGE)),
    "countries": lambda conn, driver, _page: countries_summary(countries(conn, driver)),
    "sitemaps": _sitemaps_step,
}


def main(argv: list[str] | None = None) -> int:
    """Every step, or one. A failed step fails the run; those after it still
    run, on what the last run left. Without ranks there is nothing to do."""
    global LAST_SUMMARY  # pylint: disable=global-statement
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", choices=tuple(STEPS))
    parser.add_argument("--page", type=int, default=20_000, help="graph nodes per transaction")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    done, failed = [], False
    driver = GraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]))
    with driver, psycopg.connect(_dsn()) as conn:
        ensure_tables(conn)
        for name in [args.only] if args.only else STEPS:
            try:
                done.append(STEPS[name](conn, driver, args.page))
            except (psycopg.Error, Neo4jError, DriverError) as exc:
                conn.rollback()
                failed = True
                done.append(f"{name} FAILED: {str(exc)[:200]}")
                logger.exception("%s failed", name)
                if name == "ranks":
                    break
    LAST_SUMMARY = "; ".join(done)
    logger.info("%s", LAST_SUMMARY)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
