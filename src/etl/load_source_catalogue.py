"""The platform's source catalogue into the graph (owner's decision of
2026-12-05).

Reads src/catalogue/sources.yaml, merges each loader's own DataDescription
and the environment's last successful runs (events.etl_run), and emits:

  UpsertSourceCategory  one per kind of national source
  UpsertDataSource      one per source: worldwide, EU-wide or national
  UpsertRelationship    a national source inCategory its category and
                        covers its :Country

Every entry is emitted whole, every run: the sink sets absent fields to null,
so a note or issue the catalogue dropped does not linger. Daily; a run emits
a few hundred events.

Usage::

    python -m src.etl.load_source_catalogue --dry-run
    python -m src.etl.load_source_catalogue
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import uuid
from collections import Counter
from typing import Any

from fontem_event_schemas import builders

from src.catalogue import model
from src.etl.data_description import DataDescription
from src.etl.dry_run_log import DryRunEventLog

logger = logging.getLogger(__name__)

PRODUCER = "load_source_catalogue"
ID = "http://data.fontem.eu/id/"
DOMAIN = "catalogue"

DESCRIPTION = DataDescription(
    producer="load_source_catalogue",  # a literal: the registry reads it without importing
    label="Source catalogue",
    theme="reference",
    summary="Every dataset and data source the platform uses, plans to use or has "
            "assessed, with whether it has been taken in. Sources that exist country by "
            "country (company registers, beneficial-ownership registers, procurement "
            "portals...) are grouped by kind, with each country's instance.",
    entities=("DataSource", "SourceCategory"),
    coverage="The platform's own loaders, plus the sources assessed for the backlog. A "
             "country with no instance in a category is one nobody has looked at yet, not "
             "one known to have none.",
    upstream="The platform itself (src/catalogue/sources.yaml and each loader's description)",
    update_freq="daily",
    answers=(
        "Which data sources does the platform hold?",
        "Is France's company register loaded?",
        "Which countries' beneficial-ownership registers are open to the public?",
    ),
    use="Lists the sources behind the catalogue page.",
    references=({"name": "Dargle source catalogue", "publisher": "Dargle",
                 "url": "https://dargle.eu/catalogue"},),
)

LAST_SUMMARY: str | None = None


def events(built: model.Catalogue) -> list[tuple[str, str, dict[str, Any]]]:
    """(event type, subject IRI, payload) for the whole catalogue."""
    out: list[tuple[str, str, dict[str, Any]]] = []
    for cat in built.categories:
        out.append(("UpsertSourceCategory", f"{ID}SourceCategory/{cat['category_id']}",
                    builders.upsert_source_category(**cat)))
    for src in built.sources:
        iri = f"{ID}DataSource/{src['source_id']}"
        payload = {k: v for k, v in src.items() if k != "category"}
        out.append(("UpsertDataSource", iri, builders.upsert_data_source(**payload)))
        if src["scope"] != "national":
            continue
        # Each link under its own subject: Virtuoso wipes an event's subject
        # before inserting, and the source's own triples live under its IRI.
        out.append(("UpsertRelationship", f"{iri}/category", builders.upsert_relationship(
            src_iri=iri, dst_iri=f"{ID}SourceCategory/{src['category']}",
            predicate="inCategory")))
        out.append(("UpsertRelationship", f"{iri}/country", builders.upsert_relationship(
            src_iri=iri, dst_iri=f"{ID}Country/{src['country']}", predicate="covers")))
    return out


def last_successes(database_url: str) -> dict[str, str]:
    """When each CronJob last succeeded in this environment."""
    import psycopg  # pylint: disable=import-outside-toplevel
    with psycopg.connect(database_url) as conn:
        rows = conn.execute(
            "SELECT cronjob_name, max(finished_at) FROM events.etl_run "
            "WHERE status = 'success' GROUP BY cronjob_name").fetchall()
    return {name: finished.isoformat() for name, finished in rows if finished}


def emit(log, evts: list[tuple[str, str, dict[str, Any]]]) -> int:
    """One batch for the whole catalogue."""
    with log.batch(uuid.uuid4(), producer=PRODUCER) as batch:
        for event_type, iri, payload in evts:
            batch.upsert(event_type, iri=iri, domain=DOMAIN, payload=payload)
    return len(evts)


def main(argv=None) -> int:
    """CLI entry point."""
    global LAST_SUMMARY  # pylint: disable=global-statement
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true",
                        help="build and validate the catalogue; emit nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    url = os.environ.get("EVENTS_DATABASE_URL")
    runs = last_successes(url) if url else {}
    built = model.build(model.read(), last_success=runs)
    evts = events(built)
    if args.dry_run:
        log = DryRunEventLog()
    else:
        from fontem_events import EventLog  # pylint: disable=import-outside-toplevel
        log = EventLog.from_env()
    try:
        emitted = emit(log, evts)
    finally:
        log.close()
    status = Counter(s["status"] for s in built.sources)
    LAST_SUMMARY = (f"{len(built.sources)} sources in {len(built.categories)} categories "
                    f"({', '.join(f'{k} {v}' for k, v in sorted(status.items()))}); "
                    f"{emitted} events" + (" (dry run)" if args.dry_run else ""))
    logger.info("done: %s", LAST_SUMMARY)
    return 0


if __name__ == "__main__":
    sys.exit(main())
