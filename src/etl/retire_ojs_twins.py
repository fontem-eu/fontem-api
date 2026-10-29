"""Retire the Official Journal copies of pre-eForms contracts.

The 2026-07-18 backfill emitted pre-eForms TED notices under their
Official Journal reference ("2019/S 200-484950"); the September rescan
emitted the same notices under their publication number ("484950-2019"),
which is how the loader names them since. Each became a contract, both are
current, and every total counted both: on prod 1,598,904 of the 1,598,916
reference-keyed contracts had such a twin (2026-10-29).

This job emits one RetireContractNotice per reference whose notice has
the expected shape, on the IRI the backfill used, so a replay of the log
ends without it. The sinks remove the notice and its contract, and leave
the publication-number twin, buyers and suppliers. A notice is retired
only when

- its twin is held: a :Notice, or a contract's current notice, under the
  publication number (the graph sink checks this again);
- it belongs to exactly one contract, keyed by the reference too;
- that contract has no other notice.

Anything else is counted by reason and left alone; ``--dry-run`` reports
the counts and lands nothing.

The scan pages by notice id within each year's reference prefix and never
depends on the sinks having applied what it emitted, so a re-run emits
again only what is still in the graph (a second retirement of a notice
already gone changes nothing).

Usage::

    python -m src.etl.retire_ojs_twins --dry-run
    python -m src.etl.retire_ojs_twins --years 2019 --limit 20000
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

from src.data.contract_ids import url_id
from src.etl.dry_run_log import DryRunEventLog

logger = logging.getLogger(__name__)

PRODUCER = "retire_ojs_twins"
#: The IRI load_ted_contracts emitted these notices on, reference unencoded.
IRI = "http://data.fontem.eu/id/Contract/{}"
#: Every year a reference-keyed contract exists in (2011-2024 on prod).
YEARS = tuple(range(2011, 2025))

_PAGE = """
MATCH (n:Notice)
WHERE n.ted_notice_id STARTS WITH $prefix AND n.ted_notice_id > $after
WITH n ORDER BY n.ted_notice_id LIMIT $limit
OPTIONAL MATCH (n)-[:NOTICE_OF]->(home:Contract)
WITH n, collect(home) AS homes
WITH n, homes, CASE WHEN size(homes) = 1 THEN homes[0] END AS ct
RETURN n.ted_notice_id AS nid,
       size(homes) AS homes,
       ct.contract_key AS contract_key,
       CASE WHEN ct IS NULL THEN 0
            ELSE COUNT { MATCH (:Notice)-[:NOTICE_OF]->(ct) } END AS notices
ORDER BY nid
"""

_HELD = """
UNWIND $ids AS id
RETURN id,
       EXISTS { MATCH (:Notice {ted_notice_id: id}) }
       OR EXISTS { MATCH (:Contract {ted_notice_id: id}) } AS held
"""


def skip_reason(row: dict, held: bool) -> str | None:
    """Why this notice is left alone, or None to retire it."""
    if url_id(row["nid"]) == row["nid"]:
        return "not_a_reference"
    if not held:
        return "no_twin"
    if row["homes"] != 1:
        return "no_contract" if row["homes"] == 0 else "several_contracts"
    if row["contract_key"] != row["nid"]:
        return "contract_keyed_otherwise"
    if row["notices"] != 1:
        return "contract_has_other_notices"
    return None


def _page(session, prefix: str, after: str, limit: int) -> list[dict]:
    rows = [dict(r) for r in session.run(_PAGE, prefix=prefix, after=after, limit=limit)]
    if not rows:
        return rows
    ids = sorted({url_id(r["nid"]) for r in rows})
    held = {r["id"]: r["held"] for r in session.run(_HELD, ids=ids)}
    for row in rows:
        row["held"] = held.get(url_id(row["nid"]), False)
    return rows


def retire(driver, log, *, years=YEARS, page_size: int = 2000,
           limit: int | None = None) -> Counter:
    """Emit the retirements; returns counts by outcome ('retired' or a
    skip reason)."""
    counts: Counter = Counter()
    for year in years:
        prefix, after = f"{year}/S ", ""
        while limit is None or counts["retired"] < limit:
            with driver.session() as session:
                rows = _page(session, prefix, after, page_size)
            if not rows:
                break
            after = rows[-1]["nid"]
            budget = None if limit is None else limit - counts["retired"]
            with log.batch(uuid.uuid4(), producer=PRODUCER) as emit:
                for row in rows:
                    reason = skip_reason(row, row["held"])
                    if reason is None and budget is not None and budget <= 0:
                        break
                    counts[reason or "retired"] += 1
                    if reason:
                        continue
                    emit.upsert(
                        "RetireContractNotice", iri=IRI.format(row["nid"]),
                        domain="contract",
                        payload=builders.retire_contract_notice(
                            ted_notice_id=row["nid"], superseded_by=url_id(row["nid"])),
                    )
                    if budget is not None:
                        budget -= 1
        logger.info("%d: %s", year, dict(counts))
    return counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true",
                        help="count what would be retired; emit nothing")
    parser.add_argument("--years", type=int, nargs="+", default=list(YEARS))
    parser.add_argument("--limit", type=int, default=None,
                        help="stop after this many retirements")
    parser.add_argument("--page-size", type=int, default=2000)
    parser.add_argument("--neo4j-uri", default=os.environ.get("NEO4J_URI", "bolt://neo4j:7687"))
    parser.add_argument("--neo4j-user", default=os.environ.get("NEO4J_USER", "neo4j"))
    parser.add_argument("--neo4j-password", default=os.environ.get("NEO4J_PASSWORD", ""))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    driver = GraphDatabase.driver(args.neo4j_uri, auth=(args.neo4j_user, args.neo4j_password))
    log = DryRunEventLog() if args.dry_run else EventLog.from_env()
    try:
        counts = retire(driver, log, years=args.years, page_size=args.page_size,
                        limit=args.limit)
    finally:
        driver.close()
        log.close()
    logger.info("done%s: %s", " (dry run, nothing emitted)" if args.dry_run else "",
                dict(counts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
