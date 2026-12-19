"""
Link entities to NUTS regions
=============================
Creates LOCATED_IN edges from Company, Authority, and Lobbyist nodes to the
matching NUTSRegion. Two-pass:

1. **Postcode → NUTS-3** for entities that carry a ``postal_code``. The
   Eurostat PCODE → NUTS-3 lookup is loaded from the vendored
   ``data/nuts/PCODE_2025_NUTS-2024_v2.0.zip`` and joined in Python.
2. **Country → NUTS-0** fallback for entities with no postal_code or whose
   normalised postcode isn't in the PCODE table. The match joins on
   ``country_alpha3``: entity ``country`` is stored as alpha-3 (platform
   convention), and load_nuts populates ``country_alpha3`` on every
   NUTSRegion via LocationService.

Usage:
    python -m src.etl.link_entities_to_nuts
"""
from __future__ import annotations

import argparse
import logging
import os
import time

from neo4j import GraphDatabase

from src.etl._pcode import load_lookup, normalise
from src.services.location_service import LocationService

logger = logging.getLogger(__name__)

# Labels linked by this ETL. A CohesionProject's NUTS code is linked by
# link_by_keys (detail_nuts_code -> LOCATED_IN); load_eu_knowledge_graph made
# no such edge on prod (2026-12-19).
ENTITY_LABELS = ("Company", "Authority", "Lobbyist")

# Batch size for the postcode pass — small enough that one UNWIND doesn't
# overflow the per-tx memory cap, large enough that we don't pay round-trip
# latency on every Company.
POSTCODE_BATCH_SIZE = 10_000

# How many nodes of a label one read looks at. A walk of Company (5M) is ~100
# pages at ~2 s each on prod, against db.transaction.timeout of 90 s.
POSTCODE_FETCH_PAGE = 50_000

# One window of the label, filtered after the window, in its own transaction.
# The cost of a page is its size however few candidates it holds, and a page
# with none is not the end: most candidates never resolve (non-EU postcodes)
# and stay candidates, so "fetch until empty" would not terminate.
#
# SKIP rather than a keyset because the only ordering Neo4j gives away cheaply
# here is the label scan's own: ORDER BY id(e) sorts the whole label for every
# page, which is the same timeout again (measured). Nodes added during a run
# can shift a window by a row; the MERGE is idempotent and the not-yet-linked
# filter picks up anything missed on the next run.
_FETCH_POSTCODE_CANDIDATES = """
MATCH (e:{label})
WITH e SKIP $skip LIMIT $limit
WITH e
WHERE e.postal_code IS NOT NULL
  AND e.country IS NOT NULL
  AND NOT (e)-[:LOCATED_IN]->(:NUTSRegion {{level: 3}})
RETURN elementId(e) AS eid, e.country AS a3, e.postal_code AS pc
"""

_COUNT_NODES_TEMPLATE = "MATCH (e:{label}) RETURN count(e) AS n"

# UNWIND batch write: pre-resolved (entity_eid, nuts3_code) pairs MERGE
# LOCATED_IN edges into the matching :NUTSRegion. The MATCH on the NUTSRegion
# uses the new ``code`` lookup (level + code uniqueness is guaranteed by the
# nuts-region UNIQUE constraint in stats_etl).
_MERGE_POSTCODE_EDGES = """
UNWIND $rows AS row
MATCH (e) WHERE elementId(e) = row.eid
MATCH (n:NUTSRegion {code: row.nuts3})
MERGE (e)-[:LOCATED_IN]->(n)
"""

# Country pass: candidate fetch + UNWIND-merge, same shape as the
# postcode pass. The earlier version used a single CALL { ... } IN
# TRANSACTIONS OF 10000 ROWS statement, which let Neo4j run multiple
# batches concurrently — the per-batch transactions contended on the
# same handful of NUTS-0 nodes (only ~38 exist, but ~3M Companies all
# MERGE LOCATED_IN edges into them) and the run died with a Forseti
# deadlock partway through. Driving the batches sequentially from
# Python gives identical throughput on a single-writer Neo4j without
# the lock contention.
# Country candidates for ONE page. Two changes vs the old single-shot
# read that timed out at prod scale:
#   1. ``e.country IN $linkable`` restricts to countries that actually
#      HAVE a NUTS-0 region (~38 EU members). The old query fetched every
#      unlinked entity with any country — at prod scale ~1.56M Company
#      rows, of which ~1.42M are non-EU (US, …) and can NEVER link to a
#      NUTS region. Streaming + attempting to write all 1.56M on a single
#      read transaction blew past db.transaction.timeout (90s in prod).
#      Filtering leaves only the ~137k genuinely-linkable rows.
#   2. ``LIMIT $limit`` pages the read: link_label_country drives one
#      bounded read transaction per page (see there), so no single tx is
#      ever held open across the whole label + all writes.
_FETCH_COUNTRY_CANDIDATES = """
MATCH (e:{label})
WHERE e.country IN $linkable
  AND NOT (e)-[:LOCATED_IN]->(:NUTSRegion)
RETURN elementId(e) AS eid, e.country AS a3
LIMIT $limit
"""

# The countries that have a NUTS-0 region — the only ones a country-level
# fallback can link. ~38 EU members; computed once per label pass.
_NUTS0_COUNTRIES = (
    "MATCH (n:NUTSRegion {level: 0}) "
    "RETURN collect(n.country_alpha3) AS countries"
)

_MERGE_COUNTRY_EDGES = """
UNWIND $rows AS row
MATCH (e) WHERE elementId(e) = row.eid
MATCH (n:NUTSRegion {level: 0, country_alpha3: row.a3})
MERGE (e)-[:LOCATED_IN]->(n)
"""

COUNTRY_BATCH_SIZE = 10_000

_COUNT_LABEL_TEMPLATE = (
    "MATCH (:{label})-[r:LOCATED_IN]->(:NUTSRegion) RETURN count(r) AS n"
)


def _resolve_postcode_rows(
    candidates,
    pcode_lookup: dict[tuple[str, str], str],
) -> list[dict]:
    """In-memory join of Neo4j candidate rows against the PCODE lookup.

    Returns a list of ``{"eid": <neo4j elementId>, "nuts3": <code>}`` dicts
    ready for UNWIND. Candidates whose alpha-3 country can't be mapped to
    alpha-2 (sanctioned-out, unknown) or whose normalised postcode isn't in
    the table are simply skipped — the country-level fallback will catch
    them in the second pass.
    """
    out: list[dict] = []
    for rec in candidates:
        a2 = LocationService.alpha3_to_alpha2(rec["a3"])
        if not a2:
            continue
        nuts3 = pcode_lookup.get((a2, normalise(rec["pc"])))
        if not nuts3:
            continue
        out.append({"eid": rec["eid"], "nuts3": nuts3})
    return out


def _merge_postcode_rows(driver, rows: list[dict]) -> None:
    """Write resolved rows, one transaction per batch."""
    for start in range(0, len(rows), POSTCODE_BATCH_SIZE):
        with driver.session() as write_sess:
            write_sess.run(
                _MERGE_POSTCODE_EDGES,
                rows=rows[start:start + POSTCODE_BATCH_SIZE],
            ).consume()


def link_label_postcode(
    driver,
    label: str,
    pcode_lookup: dict[tuple[str, str], str],
) -> int:
    """Postcode → NUTS-3 pass for one label.

    Walks the label one bounded read at a time, and writes what a page
    resolved to only after that read has closed. One read held open across
    the whole label and its writes is what this replaced: at prod scale it
    outlived db.transaction.timeout (90 s), so the job died on every run
    that started on a cold page cache, which is every scheduled one.

    Returns the number of MERGEd edges (after − before diff, since
    UNWIND-MERGE summaries don't separate ``created`` from ``matched``
    reliably across driver versions).
    """
    count_query = _COUNT_LABEL_TEMPLATE.format(label=label)
    fetch_query = _FETCH_POSTCODE_CANDIDATES.format(label=label)

    with driver.session() as count_sess:
        before = count_sess.run(count_query).single()["n"]
        nodes = count_sess.run(
            _COUNT_NODES_TEMPLATE.format(label=label),
        ).single()["n"]

    written = 0
    for skip in range(0, nodes, POSTCODE_FETCH_PAGE):
        with driver.session() as read_sess:
            page = list(read_sess.run(
                fetch_query, skip=skip, limit=POSTCODE_FETCH_PAGE,
            ))
        resolved = _resolve_postcode_rows(page, pcode_lookup)
        _merge_postcode_rows(driver, resolved)
        written += len(resolved)

    with driver.session() as count_sess:
        after = count_sess.run(count_query).single()["n"]
    logger.info("  %s postcode pass: matched %d candidates, edges Δ=%d",
                label, written, after - before)
    return after - before


def link_label_country(driver, label: str) -> int:
    """Country-level (NUTS-0) fallback for entities the postcode pass missed.

    Paginated: each iteration reads ONE bounded page (``LIMIT``, filtered
    to countries that have a NUTS-0 region) on a fresh read session, then
    MERGEs that page's edges on a fresh write session. Because every
    fetched row is genuinely linkable, the write links all of them, so the
    ``NOT (e)-[:LOCATED_IN]->(:NUTSRegion)`` predicate excludes them from
    the next page — progress is guaranteed and the loop terminates when a
    page comes back empty.

    Why pages instead of one streaming read: the old single-transaction
    read stayed open across the whole label scan + every write and, at
    prod scale (~1.56M unlinked Company, most of them non-EU and
    unlinkable), ran past db.transaction.timeout (90s) and died. One
    bounded tx per page keeps every transaction short; the ``$linkable``
    filter drops the ~1.42M rows that could never link anyway.

    Batches run sequentially (fresh write session each time) — only ~38
    NUTS-0 nodes exist, so concurrent batches contend on the same handful
    of edge targets (the old CALL-IN-TRANSACTIONS shape deadlocked on
    exactly that). Single-writer Neo4j gains nothing from parallelism here.
    """
    count_query = _COUNT_LABEL_TEMPLATE.format(label=label)
    fetch_query = _FETCH_COUNTRY_CANDIDATES.format(label=label)

    with driver.session() as sess:
        before = sess.run(count_query).single()["n"]
        linkable = sess.run(_NUTS0_COUNTRIES).single()["countries"]

    written = 0
    while True:
        with driver.session() as read_sess:
            page = [
                {"eid": rec["eid"], "a3": rec["a3"]}
                for rec in read_sess.run(
                    fetch_query, linkable=linkable, limit=COUNTRY_BATCH_SIZE,
                )
            ]
        if not page:
            break
        with driver.session() as write_sess:
            write_sess.run(_MERGE_COUNTRY_EDGES, rows=page).consume()
        written += len(page)

    with driver.session() as count_sess:
        after = count_sess.run(count_query).single()["n"]
    logger.info("  %s country pass: matched %d candidates, edges Δ=%d",
                label, written, after - before)
    return after - before


def run(driver, pcode_lookup: dict[tuple[str, str], str] | None = None) -> dict:
    """Two-pass link of Company, Authority, and Lobbyist nodes.

    ``pcode_lookup`` is loaded lazily from the vendored zip if not provided
    (tests inject a small fixture dict to avoid the disk read).
    """
    if pcode_lookup is None:
        pcode_lookup = load_lookup()

    t0 = time.time()
    postcode_counts: dict[str, int] = {}
    country_counts: dict[str, int] = {}
    # Both passes own their sessions per page (one read, then its writes) so
    # no transaction spans a page, and to drive batches sequentially without
    # the in-Cypher CALL-IN-TRANSACTIONS deadlock.
    for label in ENTITY_LABELS:
        logger.info("Linking %s nodes via postcode (NUTS-3) ...", label)
        postcode_counts[label] = link_label_postcode(
            driver, label, pcode_lookup,
        )
    for label in ENTITY_LABELS:
        logger.info("Linking %s nodes via country (NUTS-0 fallback) ...",
                    label)
        country_counts[label] = link_label_country(driver, label)
    return {
        "postcode_counts": postcode_counts,
        "country_counts": country_counts,
        "elapsed_s": round(time.time() - t0, 1),
    }


def main(argv=None):
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Link Company/Authority/Lobbyist nodes to their NUTS region"
    )
    parser.add_argument(
        "--neo4j-uri",
        default=os.environ.get("NEO4J_URI", "bolt://neo4j:7687"),
    )
    parser.add_argument(
        "--neo4j-user",
        default=os.environ.get("NEO4J_USER", "neo4j"),
    )
    parser.add_argument(
        "--neo4j-password",
        default=os.environ.get("NEO4J_PASSWORD", ""),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    driver = GraphDatabase.driver(
        args.neo4j_uri, auth=(args.neo4j_user, args.neo4j_password)
    )
    try:
        summary = run(driver)
    finally:
        driver.close()

    logger.info(
        "Done: postcode=%s, country=%s in %.1fs",
        summary["postcode_counts"],
        summary["country_counts"],
        summary["elapsed_s"],
    )


if __name__ == "__main__":
    main()
