"""Give each company record what TED notices say of it (src/ted_notices/profiles.py).

Two passes:

1. link: for each notice with winners in the stats store's ``ted`` schema,
   read the graph's winners and put each winning organisation on its record
   (ted.party_record). Daily, the notices published in the last week; with
   --all, every one since 2011 (about 2.5 million, an hour or two).
2. emit: for each record a linked notice names (with --all, every linked
   record), compute its profile and emit UpsertCompany with it where it is
   not the one emitted last. A record the graph does not hold is skipped: an
   UpsertCompany would make it.

Every UpsertCompany has the consolidator look at the record again (its
trigger), so --pause spaces the batches of a first run.

Usage::

    python -m src.etl.load_ted_company_profiles                 # daily
    python -m src.etl.load_ted_company_profiles --all --pause 2
    python -m src.etl.load_ted_company_profiles --all --dry-run # links, emits nothing
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
import uuid
from collections import Counter
from datetime import date, timedelta

import psycopg
from fontem_event_schemas import builders
from fontem_events import EventLog
from neo4j import GraphDatabase

from src.etl.data_description import DataDescription
from src.etl.dry_run_log import DryRunEventLog
from src.ted_notices import profiles

logger = logging.getLogger(__name__)

DESCRIPTION = DataDescription(
    producer="load_ted_company_profiles",  # a literal: the registry reads it without importing
    label="What tender notices say of a company",
    theme="procurement",
    summary=(
        "For each company that won a contract in TED: every postcode, town and region its "
        "notices give, its websites, its size, whether it is listed, and its owners' "
        "nationalities."
    ),
    entities=("Company",),
    coverage=(
        "Companies that won a TED contract since 2011, as the notices describe them: a firm's "
        "branches give their own addresses, so a company has places, not one place. Tenderers "
        "that never won are not covered yet. A sole trader's websites and e-mail domains are "
        "left out."
    ),
    upstream="TED notices kept whole (load_ted_notices)",
    update_freq="daily",
    answers=(
        "Where does a supplier that gives no number in its notices work?",
        "Is this supplier the registered company of that name, or a namesake elsewhere?",
    ),
    use=(
        "A supplier known by its name alone is linked to a registered company only where "
        "their places agree; far apart, the link waits for review."
    ),
    references=({
        "publisher": "Publications Office of the European Union",
        "name": "TED – Tenders Electronic Daily: the organisations its notices name",
        "url": "https://ted.europa.eu/en/",
        "licence_url": "https://ted.europa.eu/en/legal-notice#copyright",
        "licence": "Reusable under Commission Decision 2011/833/EU",
    },),
)

PRODUCER = "load_ted_company_profiles"
IRI = "http://data.fontem.eu/id/Company/{}"
NOTICE_PAGE = 5000
BATCH = 500


def _link_page(conn, driver, ids: list[str], counts: Counter, records: set[str]) -> None:
    """Link one page of notices."""
    with driver.session() as session:
        winners = {r["id"]: list(zip(r["ids"], r["names"] or ()))
                   for r in session.run(profiles.WINNERS_CYPHER, ids=ids)}
    held = profiles.parties(conn, list(winners))
    links = []
    for notice_id, named in winners.items():
        pairs, unmatched = profiles.link(held.get(notice_id, []), named)
        links += [(notice_id, ref, record) for ref, record in pairs]
        records.update(record for _, record in pairs)
        counts["winners"] += len(named)
        counts["unmatched"] += unmatched
    profiles.write_links(conn, list(winners), links)
    counts.update(notices=len(ids), in_graph=len(winners), links=len(links))


def link_notices(conn, driver, *, since: date | None,
                 limit: int | None = None) -> tuple[set, Counter]:
    """Pass 1. Returns the records the linked notices name, and counts."""
    counts: Counter = Counter()
    records: set[str] = set()
    after = ""
    while limit is None or counts["notices"] < limit:
        ids = profiles.notice_ids(conn, since=since, after=after, limit=NOTICE_PAGE)
        if not ids:
            break
        after = ids[-1]
        _link_page(conn, driver, ids, counts, records)
        logger.info("linked up to %s: %s", after, dict(counts))
    return records, counts


def emit_profiles(conn, driver, log, batches, *, pause: float = 0.0) -> Counter:
    """Pass 2, over pages of records."""
    counts: Counter = Counter()
    for page in batches:
        for start in range(0, len(page), BATCH):
            chunk = profiles.changed(conn, page[start:start + BATCH])
            counts["unchanged"] += min(BATCH, len(page) - start) - len(chunk)
            if not chunk:
                continue
            with driver.session() as session:
                held = {r["id"] for r in session.run(profiles.HELD_CYPHER,
                                                       ids=[r for r, _ in chunk])}
            counts["not_in_graph"] += len(chunk) - len(held)
            chunk = [(r, p) for r, p in chunk if r in held]
            with log.batch(uuid.uuid4(), producer=PRODUCER) as emit:
                for record, prof in chunk:
                    emit.upsert("UpsertCompany", iri=IRI.format(record), domain="company",
                                payload=builders.upsert_company(gmr_id=record, notice_profile=prof))
            if not isinstance(log, DryRunEventLog):
                profiles.record_emitted(conn, chunk)
            counts["emitted"] += len(chunk)
            if pause:
                time.sleep(pause)
        logger.info("profiles: %s", dict(counts))
    return counts


def _pages(records: set[str], size: int = 5000):
    ordered = sorted(records)
    for start in range(0, len(ordered), size):
        yield ordered[start:start + size]


def _graph():
    uri = os.environ.get("NEO4J_URI", "bolt://neo4j:7687")
    auth = (os.environ.get("NEO4J_USER", "neo4j"), os.environ.get("NEO4J_PASSWORD", ""))
    return GraphDatabase.driver(uri, auth=auth)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--all", action="store_true", help="every notice since 2011")
    parser.add_argument("--days", type=int, default=7,
                        help="the notices published in this many days (default 7)")
    parser.add_argument("--limit", type=int, default=None,
                        help="stop linking after this many notices")
    parser.add_argument("--pause", type=float, default=0.0,
                        help="seconds between emitted batches")
    parser.add_argument("--dry-run", action="store_true",
                        help="link and count; emit nothing and note nothing as emitted")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    dsn = os.environ["STATS_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    driver = _graph()
    log = EventLog.from_env() if not args.dry_run else DryRunEventLog()
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            profiles.ensure_schema(conn)
            since = None if args.all else date.today() - timedelta(days=args.days)
            records, linked = link_notices(conn, driver, since=since, limit=args.limit)
            every = args.all and args.limit is None
            batches = profiles.all_records(conn) if every else _pages(records)
            emitted = emit_profiles(conn, driver, log, batches, pause=args.pause)
    finally:
        driver.close()
        log.close()
    logger.info("done%s: linked %s; profiles %s", " (dry run)" if args.dry_run else "",
                dict(linked), dict(emitted))
    if linked["winners"] and linked["unmatched"] > 0.05 * linked["winners"]:
        logger.error("more than 5%% of the graph's winners found no organisation in their notice")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
