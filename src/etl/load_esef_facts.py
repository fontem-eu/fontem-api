"""Every fact of every ESEF report into the stats store's ``esef`` schema.

    python -m src.etl.load_esef_facts [--facts-dir DIR] [--country FR ...]
                                      [--lei LEI ...] [--limit N]

esef-data-fetcher keeps each report's facts as one gzipped JSON-lines file
under ``<esef dir>/facts/<LEI>/<period end>/ESEF/<country>/<n>/``. This loads
them (src/esef_facts/store.py): a report already loaded in the same format
is skipped, so a weekly run only takes the new reports. ``--country`` and
``--lei`` load a slice (fontem-shared holds the French filers only).

France's reports converted from DILA's ESEF packages (esef-data-fetcher
src/dila.py) mirror DILA's URL instead: ``OPENDATA/AMF/<dir>/<year>/<n>/``.
They are French by where they come from; their LEI is in the header.

The graph keeps the summary (load_eu_listings: FinancialYear); this keeps
the rest, for SQL (the ``store-filings`` article).
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path

import psycopg

from src.esef_facts import store
from src.etl.data_description import DataDescription

logger = logging.getLogger(__name__)

DESCRIPTION = DataDescription(
    producer="load_esef_facts",  # a literal: the registry reads it without importing
    label="EU Filings (ESEF), every fact",
    theme="corporate",
    summary=(
        "Every figure, text and note that EU listed companies tag in their annual "
        "financial reports: the full statements, the equity statement's columns "
        "(dividends to owners and to minority shareholders), segments, tax, related "
        "parties and the lists of subsidiaries."
    ),
    entities=("esef.report", "esef.fact", "esef.primary_fact", "esef.latest_fact"),
    coverage=(
        "Held in the statistics warehouse, not the knowledge graph: read the "
        "documentation article store-filings, then query it with SQL. The reports "
        "filings.xbrl.org holds (EU and EEA issuers filing under ESEF, and Ukrainian "
        "IFRS filers), up to five years each. A company's own concepts carry its prefix "
        "and have no label here. Notes are kept as tagged text blocks (HTML). The "
        "graph's FinancialYear holds a summary of the same reports."
    ),
    upstream="filings.xbrl.org, via esef-data-fetcher's facts files",
    update_freq="weekly",
    answers=(
        "How much did LVMH pay its minority shareholders in dividends in 2024?",
        "Which French listed companies name Agache as their ultimate parent?",
        "What income tax did a group pay in cash, year by year?",
        "Which companies list a given subsidiary in their notes?",
    ),
    use=(
        "Weekly, after the fetcher, the platform loads each new report's facts so any "
        "figure in a filing can be read without re-processing the reports."
    ),
    references=(
        {
            "name": "filings.xbrl.org (ESEF annual financial reports)",
            "publisher": "XBRL International",
            "maintainer": ("filings@xbrl.org; filings come from each country's Officially "
                           "Appointed Mechanism"),
            "url": "https://filings.xbrl.org/",
            "licence": "No restrictions on how the data can be used",
            "licence_url": "https://filings.xbrl.org/docs/about",
        },
    ),
)

#: Read by src.etl._run_wrapper into events.etl_run.summary.
LAST_SUMMARY: str | None = None

#: More failed files than this share fails the run (one bad file does not).
MAX_FAILED_SHARE = 0.01
#: The first folder of the facts converted from DILA's packages: French ones.
DILA_ROOT = "OPENDATA"


def facts_files(root: Path, countries: Iterable[str] = (),
                leis: Iterable[str] = ()) -> Iterator[Path]:
    """The facts files under ``root``, in a stable order, optionally only
    those filed in ``countries`` (FR, DE...) or by ``leis``. The path is
    ``<LEI>/<period end>/ESEF/<country>/<n>/<name>.jsonl.gz``, or for a
    report from DILA ``OPENDATA/AMF/<dir>/<year>/<n>/<file>.jsonl.gz``."""
    wanted_countries = {c.upper() for c in countries}
    wanted_leis = {lei.upper() for lei in leis}
    for path in sorted(root.glob("*/*/*/*/*/*.jsonl.gz")):
        parts = path.relative_to(root).parts
        dila = parts[0] == DILA_ROOT
        if wanted_countries and ("FR" if dila else parts[3].upper()) not in wanted_countries:
            continue
        if wanted_leis and _lei(path, parts, dila).upper() not in wanted_leis:
            continue
        yield path


def _lei(path: Path, parts: tuple[str, ...], dila: bool) -> str:
    """A facts file's LEI: its first folder, or for DILA's its header's."""
    return store.read_header(path).lei if dila else parts[0]


def load(dsn: str, paths: Iterable[Path]) -> Counter:
    """Load the files; returns how many were loaded, current and failed."""
    outcome: Counter = Counter()
    with psycopg.connect(dsn, autocommit=True) as conn:
        store.ensure_schema(conn)
        for path in paths:
            try:
                outcome[store.load_file(conn, path)] += 1
            except (OSError, ValueError, KeyError, psycopg.DataError) as exc:
                logger.warning("not loaded: %s: %s", path, exc)
                outcome["failed"] += 1
            done = sum(outcome.values())
            if done % 500 == 0:
                logger.info("%d files: %s", done, dict(outcome))
        outcome["primary_changed"] = store.mark_primary(conn)
        outcome.update({f"held_{k}": v for k, v in store.counts(conn).items()})
    return outcome


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    global LAST_SUMMARY  # pylint: disable=global-statement
    parser = argparse.ArgumentParser(prog="load_esef_facts", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--facts-dir", type=Path, default=Path(os.environ.get(
        "ESEF_FACTS_DIR", os.environ.get("GMR_ESEF_DATA_DIR", "/esef-data/esef") + "/facts")))
    parser.add_argument("--country", action="append", default=[],
                        help="only reports filed in this country (FR); repeatable")
    parser.add_argument("--lei", action="append", default=[],
                        help="only this filer's reports; repeatable")
    parser.add_argument("--limit", type=int, default=0, help="at most N files (trials)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not args.facts_dir.is_dir():
        logger.error("no facts directory at %s: has esef-data-fetcher written one?",
                     args.facts_dir)
        return 1
    dsn = os.environ["STATS_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    paths = list(facts_files(args.facts_dir, args.country, args.lei))
    if args.limit:
        paths = paths[:args.limit]
    outcome = load(dsn, paths)
    LAST_SUMMARY = (f"{len(paths)} files: {outcome['loaded']} loaded, {outcome['current']} "
                    f"already current, {outcome['failed']} failed; held "
                    f"{outcome['held_reports']} reports ({outcome['held_primary']} primary) "
                    f"from {outcome['held_filers']} filers")
    logger.info("summary: %s", LAST_SUMMARY)
    if paths and outcome["failed"] > MAX_FAILED_SHARE * len(paths):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
