"""Retire the copies of TED modifications stored without leading zeros.

The July 2026 backfill of contract modifications named its notices as TED's
search API does ("92074-2023"); the September rescan of the archives named
the same notices as they print their own number ("092074-2023"). Both are in
the graph: 18,560 pairs on 2026-12-14 (fontem-api#812). In 2,618 of them the
copy stands as a contract of its own and is counted twice, and in 4,869 it is
its contract's current notice although it never stated its suppliers.

This job emits one RetireContractNotice per copy, on the IRI the backfill
used, so a replay of the log ends without it. The sink removes the notice,
removes a contract left without one, and rolls up a contract that keeps
another (fontem-neo4j-sink#353, which has to run first). A copy is retired
only while the padded notice is held; the sink checks that again.

A re-run emits again only what is still in the graph.

Usage::

    python -m src.etl.retire_unpadded_twins --dry-run
    python -m src.etl.retire_unpadded_twins --limit 10
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import uuid
from collections import Counter

from fontem_event_schemas import builders
from fontem_events import EventLog
from neo4j import GraphDatabase

from src.etl.dry_run_log import DryRunEventLog

logger = logging.getLogger(__name__)

PRODUCER = "retire_unpadded_twins"
IRI = "http://data.fontem.eu/id/Contract/{}"
BATCH = 500

_COPIES = """
MATCH (n:Notice) WHERE n.ted_notice_id =~ '[1-9][0-9]{0,4}-[0-9]{4}'
WITH n.ted_notice_id AS nid
RETURN nid, EXISTS { MATCH (:Notice {ted_notice_id: right('000000' + nid, 11)}) } AS held
ORDER BY nid
"""


def padded(number: str) -> str:
    """"92074-2023" as a notice from before eForms prints it."""
    return number.rjust(11, "0")


def retire(driver, log, *, limit: int | None = None) -> Counter:
    """Emit the retirements; returns counts by outcome."""
    with driver.session() as session:
        rows = [dict(r) for r in session.run(_COPIES)]
    copies = [r["nid"] for r in rows if r["held"]]
    counts = Counter(no_twin=len(rows) - len(copies))
    copies = copies[:limit]
    for start in range(0, len(copies), BATCH):
        with log.batch(uuid.uuid4(), producer=PRODUCER) as emit:
            for nid in copies[start:start + BATCH]:
                emit.upsert(
                    "RetireContractNotice", iri=IRI.format(nid), domain="contract",
                    payload=builders.retire_contract_notice(
                        ted_notice_id=nid, superseded_by=padded(nid),
                        reason="unpadded_number_twin"))
                counts["retired"] += 1
        logger.info("%s", dict(counts))
    return counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true",
                        help="count what would be retired; emit nothing")
    parser.add_argument("--limit", type=int, default=None,
                        help="stop after this many retirements")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    driver = GraphDatabase.driver(
        os.environ.get("NEO4J_URI", "bolt://neo4j:7687"),
        auth=(os.environ.get("NEO4J_USER", "neo4j"), os.environ.get("NEO4J_PASSWORD", "")))
    log = DryRunEventLog() if args.dry_run else EventLog.from_env()
    try:
        counts = retire(driver, log, limit=args.limit)
    finally:
        driver.close()
        log.close()
    logger.info("done%s: %s", " (dry run, nothing emitted)" if args.dry_run else "", dict(counts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
