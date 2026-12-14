"""Every TED notice, whole, into the stats store's ``ted`` schema
(src/ted_notices/store.py).

    python -m src.etl.load_ted_notices                       # what is not read yet
    python -m src.etl.load_ted_notices --months 2026-10      # these months, again
    python -m src.etl.load_ted_notices --packages-only --workers 4

The monthly packages TED publishes are kept in the in-cluster object store
(TedPackageStore): the load reads them there, and asks TED only for a past
month that is not kept yet. The current month's awards and modifications
come from the XML the daily contract load keeps (TedRawStore); the month's
package brings the rest once it is out.

A source read with the same parser is not read again. A newer parser reads
everything again, from the kept packages.
"""
from __future__ import annotations

import argparse
import io
import logging
import os
import sys
import tarfile
import tempfile
from collections import Counter, deque
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timezone
from importlib.metadata import version
from itertools import islice
from pathlib import Path
from typing import IO, Iterable, Iterator

import httpx
import psycopg

from src.data.ted_raw_store import TedPackageStore, TedRawStore
from src.etl.data_description import DataDescription
from src.etl.load_ted_contracts import _download_monthly
from src.ted_notices import rows as ted_rows
from src.ted_notices import store

logger = logging.getLogger(__name__)

DESCRIPTION = DataDescription(
    producer="load_ted_notices",  # a literal: the registry reads it without importing
    label="TED notices, whole",
    theme="procurement",
    summary=(
        "Every notice published in TED since 2011, kept whole: plans, calls for tenders, "
        "awards and contract changes, with everything each one says and every organisation "
        "it names."
    ),
    entities=("ted.notice", "ted.party"),
    coverage=(
        "Held in the statistics warehouse for the platform's own use, not the knowledge "
        "graph and not open to SQL queries: a notice can print a sole trader's tax number. "
        "Contact persons, phones, mailboxes and home addresses are left out. The current "
        "month holds awards and contract changes only, until TED publishes the month's "
        "package. Tenders above the EU thresholds only, as in TED."
    ),
    upstream="TED (Tenders Electronic Daily), monthly XML packages",
    update_freq="daily",
    answers=(
        "Where is a supplier that a notice names without a number?",
        "Why was a contract awarded without a call, and why was it changed?",
        "How many bids came from small companies or from another country?",
    ),
    use=(
        "The contract pages read their awards from the graph; this keeps the rest of every "
        "notice, so that a supplier can be told from its namesakes by its town, and a new "
        "question does not need the archives again."
    ),
    references=(
        {
            "name": "TED – Tenders Electronic Daily (bulk XML packages)",
            "publisher": "Publications Office of the European Union",
            "url": "https://ted.europa.eu/en/simap/developers-corner-for-reusers",
            "licence": ("Procurement notices freely reusable for commercial or non-commercial "
                        "purposes (Commission Decision 2011/833/EU)"),
            "licence_url": "https://ted.europa.eu/en/legal-notice#copyright",
        },
    ),
)

#: Read by src.etl._run_wrapper into events.etl_run.summary.
LAST_SUMMARY: str | None = None

FIRST_MONTH = (2011, 1)
DAILY = "daily"
#: More unreadable notices than this share fails the run.
MAX_UNREADABLE_SHARE = 0.001
_CHUNK = 100
_BATCH = 1000


def parser_version() -> str:
    """The eforms-parser that reads the notices: what a source is read with."""
    return version("eforms-parser")


def months(until: date) -> list[str]:
    """Every month with a package: from January 2011 to the one before
    ``until``'s."""
    year, month = FIRST_MONTH
    out = []
    while (year, month) < (until.year, until.month):
        out.append(f"{year}-{month:02d}")
        year, month = (year, month + 1) if month < 12 else (year + 1, 1)
    return out


def package_xml(source: IO[bytes]) -> Iterator[bytes]:
    """The XML files of a monthly package: in it, or in a day's archive in it."""
    with tarfile.open(fileobj=source, mode="r|*") as outer:
        for member in outer:
            held = outer.extractfile(member) if member.isfile() else None
            if held is None:
                continue
            if member.name.endswith(".xml"):
                yield held.read()
            elif member.name.endswith((".tar.gz", ".tgz")):
                with tarfile.open(fileobj=io.BytesIO(held.read()), mode="r:gz") as day:
                    for name in day:
                        if name.name.endswith(".xml") and name.isfile():
                            yield day.extractfile(name).read()


def _chunks(items: Iterable[bytes], size: int) -> Iterator[list[bytes]]:
    items = iter(items)
    while chunk := list(islice(items, size)):
        yield chunk


def _read_all(documents: Iterable[bytes], pool: ProcessPoolExecutor | None,
              ahead: int) -> Iterator[tuple[list[ted_rows.Rows], int]]:
    """Each chunk's rows, read in the pool, at most ``ahead`` chunks at once."""
    chunks = _chunks(documents, _CHUNK)
    if pool is None:
        yield from map(ted_rows.read_many, chunks)
        return
    running = deque(pool.submit(ted_rows.read_many, c) for c in islice(chunks, ahead))
    while running:
        yield running.popleft().result()
        if (chunk := next(chunks, None)) is not None:
            running.append(pool.submit(ted_rows.read_many, chunk))


def load(conn: psycopg.Connection, documents: Iterable[bytes],
         pool: ProcessPoolExecutor | None = None, ahead: int = 8) -> Counter:
    """Read the documents and write them; returns what happened."""
    outcome: Counter = Counter()
    waiting: list[ted_rows.Rows] = []
    for read, unreadable in _read_all(documents, pool, ahead):
        outcome["unreadable"] += unreadable
        outcome["read"] += len(read) + unreadable
        waiting += read
        if len(waiting) >= _BATCH:
            outcome += store.write(conn, waiting)
            waiting = []
    if waiting:
        outcome += store.write(conn, waiting)
    return outcome


def _load_month(conn, packages, month: str, pool, ahead: int) -> Counter:
    year, number = map(int, month.split("-"))
    with tempfile.TemporaryDirectory(prefix="ted-") as scratch:
        path = _download_monthly(year, number, Path(scratch), packages)
        with open(path, "rb") as source:
            return load(conn, package_xml(source), pool, ahead)


def _load_daily(conn, raw: TedRawStore, since: datetime) -> tuple[Counter, datetime]:
    """The notices the daily contract load kept after ``since``, and the
    time of the last."""
    newest = since

    def documents() -> Iterator[bytes]:
        nonlocal newest
        for modified, xml in raw.iter_since(since):
            newest = max(newest, modified)
            yield xml

    return load(conn, documents()), newest


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="load_ted_notices", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--months", type=lambda t: [m.strip() for m in t.split(",")],
                        help="these months (YYYY-MM,...), read before or not")
    parser.add_argument("--newest-first", action="store_true",
                        help="start with the latest month")
    parser.add_argument("--packages-only", action="store_true",
                        help="leave the current month's daily notices")
    parser.add_argument("--workers", type=int, default=1, help="processes reading XML")
    return parser


class _Load:
    """One run: what it reads with, and what became of it."""

    def __init__(self, conn: psycopg.Connection, workers: int) -> None:
        self._conn = conn
        self._workers = workers
        self._packages = TedPackageStore.from_env()
        self.parser = parser_version()
        self.total: Counter = Counter()
        self.failed: list[str] = []

    def months(self, todo: list[str]) -> None:
        """These months' packages."""
        if self._workers < 2:
            for month in todo:
                self._month(month, None)
            return
        with ProcessPoolExecutor(self._workers) as pool:
            for month in todo:
                self._month(month, pool)

    def _month(self, month: str, pool: ProcessPoolExecutor | None) -> None:
        try:
            outcome = _load_month(self._conn, self._packages, month, pool, 2 * self._workers)
        except httpx.HTTPStatusError as exc:
            # Last month's package comes out some days into this one.
            logger.warning("%s: not published yet (%s)", month, exc.response.status_code)
            return
        logger.info("%s: %s", month, dict(outcome))
        self.total += outcome + Counter(months=1)
        if outcome["unreadable"] > MAX_UNREADABLE_SHARE * outcome["read"]:
            self.failed.append(month)
        else:
            self._record(month, outcome)

    def daily(self, since: datetime) -> None:
        """What the daily contract load kept after ``since``."""
        raw = TedRawStore.from_env()
        if raw is None:
            return
        outcome, newest = _load_daily(self._conn, raw, since)
        logger.info("daily: %s", dict(outcome))
        self.total += outcome
        self._record(DAILY, outcome, newest)

    def _record(self, name: str, outcome: Counter, read_until: datetime | None = None) -> None:
        store.record(self._conn, name, self.parser, notices=outcome["read"],
                     unreadable=outcome["unreadable"], read_until=read_until)

    def summary(self) -> str:
        """The run in one line."""
        total = self.total
        line = (f"{total['months']} months; {total['read']} notices read, {total['notices']} "
                f"written with {total['parties']} organisations, {total['older']} held newer, "
                f"{total['unreadable']} unreadable")
        return f"{line}; too many unreadable in {', '.join(self.failed)}" if self.failed else line


def _run(conn: psycopg.Connection, args: argparse.Namespace) -> tuple[str, int]:
    """Load what there is to load; returns the summary and the exit code."""
    store.ensure_schema(conn)
    run = _Load(conn, args.workers)
    done = store.loaded(conn, run.parser)
    today = datetime.now(timezone.utc).date()
    todo = args.months or [m for m in months(today) if m not in done]
    run.months(todo[::-1] if args.newest_first else todo)
    if not (args.packages_only or args.months):
        run.daily(done.get(DAILY) or datetime(today.year, today.month, 1, tzinfo=timezone.utc))
    return run.summary(), int(bool(run.failed))


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    global LAST_SUMMARY  # pylint: disable=global-statement
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    dsn = os.environ["STATS_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    with psycopg.connect(dsn, autocommit=True) as conn:
        LAST_SUMMARY, code = _run(conn, args)
    logger.info("summary: %s", LAST_SUMMARY)
    return code


if __name__ == "__main__":
    sys.exit(main())
