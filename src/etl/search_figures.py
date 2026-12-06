"""The contract figures a company's or a public body's search result shows.

A company's card says how many contracts it won and what they were worth,
a public body's what it awarded: counted the way the entity's own page
counts them (graph_contract_source.get_company_contracts and
get_authority_contracts) — every record SAME_AS joins, each contract once,
the trusted value (_value_quality). The search router reads the rows a page
shows from ``search.entity_figures``, by key; nothing is asked of the graph
per search.

Run nightly by the rank job (src/etl/search_rank.py), after the ranks: the
clusters it sums over are the ones the ranks just wrote to
``search.entity_lex.cluster_id``.

1. Each record's own contracts, page by page from the graph.
2. Every cluster two or more of whose records hold contracts, counted
   again over all of them: one contract often names several records of
   one company, and adding the records' counts would count it twice
   (prod, 2026-12-06: 424 of 500 sampled company clusters, a quarter of
   their contracts). Where one record holds contracts, its own figures are
   the cluster's.
3. Every record's cluster figures, into search.entity_figures where they
   changed; ``lex_state['figures']`` records when.

Usage (alone; the rank job runs it every night):
    python -m src.etl.search_rank --figures-only
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass

import psycopg
from neo4j import GraphDatabase, READ_ACCESS

from src.data.graph._value_quality import canonical_count, trusted_value_sum
from src.etl.search_store import copy_rows, now_iso, set_state

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FigureSpec:
    """Whose contracts a search entity_type's card counts."""
    entity_type: str
    label: str
    key: str
    #: The pattern from the node ``n`` to the contracts ``ct`` it counts.
    contracts: str


#: A company counts the contracts it won, a public body those it awarded —
#: what the contracts panel on each page totals.
FIGURE_SPECS: tuple[FigureSpec, ...] = (
    FigureSpec("company", "Company", "gmr_id", "(n)<-[:AWARDED_TO]-(ct:Contract)"),
    FigureSpec("authority", "Authority", "authority_id", "(n)-[:AWARDED]->(ct:Contract)"),
)

#: Nodes per figures transaction. Smaller than the ranks' pages: reading
#: every contract's value is what costs (prod, cold: 20,000 authorities and
#: their 275,000 contracts in 27 s, against a 90 s transaction timeout).
FIGURES_PAGE = 5_000


def figures_query(spec: FigureSpec) -> str:
    """One page of ``spec``'s nodes, ordered by key, each with its own
    contracts counted and valued as the page counts them."""
    return (
        f"MATCH (n:{spec.label}) WHERE n.{spec.key} > $after\n"
        f"WITH n ORDER BY n.{spec.key} LIMIT $page\n"
        f"CALL (n) {{\n"
        f"  MATCH {spec.contracts}\n"
        # A contract two edges reach is one contract (identity.py).
        f"  WITH DISTINCT ct\n"
        f"  RETURN {canonical_count('ct')} AS contracts, {trusted_value_sum('ct')} AS value_eur\n"
        f"}}\n"
        f"RETURN n.{spec.key} AS id, contracts, value_eur"
    )


def cluster_figures_query(spec: FigureSpec) -> str:
    """Batches of clusters, each counted over all its records at once: a
    contract awarded to two records of one company is one contract, as on
    the page. Prod, 2026-12-06: summing the records' own counts instead
    overcounted 424 of 500 company clusters, by a quarter of their contracts."""
    return (
        "UNWIND $clusters AS cl\n"
        "CALL (cl) {\n"
        "  UNWIND cl.ids AS id\n"
        f"  MATCH (n:{spec.label} {{{spec.key}: id}})\n"
        f"  MATCH {spec.contracts}\n"
        "  WITH DISTINCT ct\n"
        f"  RETURN {canonical_count('ct')} AS contracts, {trusted_value_sum('ct')} AS value_eur\n"
        "}\n"
        "RETURN cl.k AS k, contracts, value_eur"
    )


#: Clusters per recount transaction.
CLUSTER_BATCH = 1_000

_FIGURE_STAGE_DDL = [
    "DROP TABLE IF EXISTS search.figure_stage, search.figure_cluster_stage",
    "CREATE UNLOGGED TABLE search.figure_stage (entity_type text NOT NULL, "
    "entity_id text NOT NULL, contracts integer NOT NULL, value_eur double precision NOT NULL)",
    "CREATE UNLOGGED TABLE search.figure_cluster_stage (entity_type text NOT NULL, "
    "k text NOT NULL, contracts integer NOT NULL, value_eur double precision NOT NULL)",
]

#: The clusters two or more of whose records have contracts: only there can
#: a contract be reached twice, so only there is the cluster recounted. Where
#: one record has contracts, its own figures are the cluster's.
_SHARED_CLUSTERS_SQL = """
SELECT l.cluster_id, array_agg(f.entity_id ORDER BY f.entity_id)
  FROM search.figure_stage f
  JOIN search.entity_lex l USING (entity_type, entity_id)
 WHERE f.entity_type = %s AND l.cluster_id IS NOT NULL
 GROUP BY l.cluster_id
HAVING count(*) > 1
 ORDER BY l.cluster_id"""

#: From the records' figures to every record's cluster figures, then into
#: search.entity_figures — only what changed. A record SAME_AS joins to
#: others shows its cluster's figures, as its page does (it totals the whole
#: identity class), and so does a member with no contracts of its own. Per
#: type: a public body listed as a :Company is SAME_AS its :Authority, and
#: its company card counts what it won, its authority card what it awarded.
#: Values to the cent, so a sum taken in another order is not a change.
_FIGURES_APPLY_SQL = [
    """CREATE TEMP TABLE figure_own ON COMMIT DROP AS
       SELECT f.entity_type, f.entity_id, f.contracts, f.value_eur,
              coalesce(l.cluster_id, f.entity_type || ':' || f.entity_id) AS k
         FROM search.figure_stage f
         LEFT JOIN search.entity_lex l USING (entity_type, entity_id)""",
    # A recounted cluster's figures; otherwise its one record's own.
    """CREATE TEMP TABLE figure_class ON COMMIT DROP AS
       SELECT entity_type, k, contracts,
              round(value_eur::numeric, 2)::double precision AS value_eur
         FROM search.figure_cluster_stage
       UNION ALL
       SELECT o.entity_type, o.k, sum(o.contracts)::integer,
              round(sum(o.value_eur)::numeric, 2)::double precision
         FROM figure_own o
        WHERE NOT EXISTS (SELECT 1 FROM search.figure_cluster_stage s
                           WHERE s.entity_type = o.entity_type AND s.k = o.k)
        GROUP BY o.entity_type, o.k""",
    """CREATE TEMP TABLE figure_new ON COMMIT DROP AS
       SELECT o.entity_type, o.entity_id, c.contracts, c.value_eur
         FROM figure_own o JOIN figure_class c USING (entity_type, k)
       UNION
       SELECT l.entity_type, l.entity_id, c.contracts, c.value_eur
         FROM search.entity_lex l
         JOIN figure_class c ON c.entity_type = l.entity_type AND c.k = l.cluster_id
        WHERE l.cluster_id IS NOT NULL""",
    "CREATE INDEX ON figure_new (entity_type, entity_id)",
    "ANALYZE figure_new",
    """INSERT INTO search.entity_figures AS f (entity_type, entity_id, contracts, value_eur)
       SELECT entity_type, entity_id, contracts, value_eur FROM figure_new
       ON CONFLICT (entity_type, entity_id) DO UPDATE
          SET contracts = EXCLUDED.contracts, value_eur = EXCLUDED.value_eur
        WHERE (f.contracts, f.value_eur)
              IS DISTINCT FROM (EXCLUDED.contracts, EXCLUDED.value_eur)""",
    # Whatever has no contracts any more.
    """DELETE FROM search.entity_figures f
        WHERE NOT EXISTS (SELECT 1 FROM figure_new n
                           WHERE n.entity_type = f.entity_type AND n.entity_id = f.entity_id)""",
]


def _stage_figures(driver, conn: psycopg.Connection, spec: FigureSpec, page: int) -> int:
    """Stage one type's own figures, page by page; returns rows staged."""
    query = figures_query(spec)
    after, staged = "", 0
    while True:
        with driver.session(default_access_mode=READ_ACCESS) as session:
            records = list(session.run(query, after=after, page=page))
        if not records:
            break
        batch = [(spec.entity_type, rec["id"], int(rec["contracts"] or 0),
                  float(rec["value_eur"] or 0))
                 for rec in records if (rec["contracts"] or 0) > 0 or (rec["value_eur"] or 0) > 0]
        copy_rows(conn, "search.figure_stage",
              ["entity_type", "entity_id", "contracts", "value_eur"], batch)
        conn.commit()
        staged += len(batch)
        after = records[-1]["id"]
        if len(records) < page:
            break
    logger.info("figures: %s — %d with contracts", spec.entity_type, staged)
    return staged


def _recount_clusters(driver, conn: psycopg.Connection, spec: FigureSpec,
                      batch: int = CLUSTER_BATCH) -> int:
    """Count each of ``spec``'s shared clusters over all its records;
    returns the clusters recounted."""
    with conn.cursor() as cur:
        cur.execute(_SHARED_CLUSTERS_SQL, (spec.entity_type,))
        clusters = [{"k": k, "ids": list(ids)} for k, ids in cur.fetchall()]
    query = cluster_figures_query(spec)
    for start in range(0, len(clusters), batch):
        with driver.session(default_access_mode=READ_ACCESS) as session:
            records = list(session.run(query, clusters=clusters[start:start + batch]))
        copy_rows(conn, "search.figure_cluster_stage",
              ["entity_type", "k", "contracts", "value_eur"],
              [(spec.entity_type, rec["k"], int(rec["contracts"] or 0),
                float(rec["value_eur"] or 0)) for rec in records])
        conn.commit()
    logger.info("figures: %s — %d clusters recounted", spec.entity_type, len(clusters))
    return len(clusters)


def count_figures(conn: psycopg.Connection, driver, page: int = FIGURES_PAGE) -> dict:
    """Stage every record's own figures from the graph, then write each
    record's cluster figures where they changed. Returns the state."""
    started = time.monotonic()
    with conn.cursor() as cur:
        for stmt in _FIGURE_STAGE_DDL:
            cur.execute(stmt)
    conn.commit()
    staged = sum(_stage_figures(driver, conn, spec, page) for spec in FIGURE_SPECS)
    recounted = sum(_recount_clusters(driver, conn, spec) for spec in FIGURE_SPECS)
    changed = 0
    with conn.cursor() as cur:
        for stmt in _FIGURES_APPLY_SQL:
            cur.execute(stmt)
            if stmt.lstrip().startswith(("INSERT", "DELETE")):
                changed += cur.rowcount or 0
        cur.execute("SELECT count(*) FROM figure_new")
        entities = cur.fetchone()[0]
    state = {
        "computed_at": now_iso(),
        "records_with_contracts": staged,
        "clusters_recounted": recounted,
        "entities": entities,
        "rows_changed": changed,
        "duration_s": round(time.monotonic() - started, 1),
    }
    # The figures and the state that dates them land together.
    set_state(conn, "figures", state)
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS search.figure_stage, search.figure_cluster_stage")
    conn.commit()
    return state


def figures(dsn: str, page: int = FIGURES_PAGE) -> dict | None:
    """Count every company's and public body's contracts into
    search.entity_figures; returns what lex_state['figures'] records, or
    None where the table is not there yet (the search-migrate hook makes it)."""
    with psycopg.connect(dsn) as conn:
        if not conn.execute(
                "SELECT to_regclass('search.entity_figures') IS NOT NULL").fetchone()[0]:
            logger.warning("figures: search.entity_figures is missing — "
                           "the search-migrate hook has not created it yet; skipped")
            return None
        driver = GraphDatabase.driver(
            os.environ["NEO4J_URI"],
            auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]),
        )
        try:
            return count_figures(conn, driver, page)
        finally:
            driver.close()


def figures_summary(state: dict | None) -> str:
    """One line for the run's summary."""
    if state is None:
        return "figures: skipped (no search.entity_figures yet)"
    return (f"figures: {state['entities']} entities, "
            f"{state['rows_changed']} rows changed in {state['duration_s']} s")
