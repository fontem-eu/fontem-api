"""Sync the stats datasets of one source that has a CronJob of its own.

    python -m src.etl.sync_stats_source --source oecd
    python -m src.etl.sync_stats_source --source taxobs [--force]

The OECD's tax revenue and the EU Tax Observatory's country files live in
the stats store like Eurostat's, but each source is synced here, by its
own CronJob (deployment-etl, cronjob-stats-sources.yaml), rather than by
the fontem-stats sweep: so each has an events.etl_run row per run, an
Uptime Kuma freshness monitor and a cadence in the DQ freshness check.
``OWN_JOB_SOURCES`` lists them, and the sweep leaves them out.

A run registers the source's seed rows (so a new store needs no
register-seed first), then syncs each. The source's probe decides
whether there is anything new; ``--force`` reloads regardless. Any
dataset failing fails the run.
"""
from __future__ import annotations

import argparse
import logging
import sys

from src.stats_etl.datasets import OWN_JOB_SOURCES, SEED_DATASETS
from src.stats_etl.db import StatsDatabase
from src.stats_etl.loader import sync_many

logger = logging.getLogger(__name__)

#: Read by src.etl._run_wrapper into events.etl_run.summary.
LAST_SUMMARY: str | None = None


def main(argv: list[str] | None = None) -> int:
    global LAST_SUMMARY  # pylint: disable=global-statement
    parser = argparse.ArgumentParser(prog="sync_stats_source", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", required=True, choices=sorted(OWN_JOB_SOURCES))
    parser.add_argument("--force", action="store_true",
                        help="reload even when the probe says nothing changed")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    seeds = [d for d in SEED_DATASETS if d.source == args.source]
    db = StatsDatabase()
    for ds in seeds:
        db.upsert_dataset(ds)
    results = sync_many([d.code for d in seeds], force=args.force)

    failed = [r for r in results if r.status == "failed"]
    LAST_SUMMARY = ", ".join(
        f"{r.code} {r.status}" + (f" {r.rows_total} rows" if r.status == "success" else "")
        for r in results)
    print(f"summary: {LAST_SUMMARY}")
    for r in failed:
        logger.error("%s failed: %s", r.code, r.error)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
