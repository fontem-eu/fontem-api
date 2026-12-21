"""The kept PDFs read once each for the official numbers they print.

``infofin.doc_read``   one row per PDF read: by which version of the reader,
                       with what outcome, its pages and characters.
``infofin.doc_number`` the numbers it prints (numbers.py), how often, and on
                       which page first.

The files come from the object store (cache.py), never from DILA. READER is
the reader's version: raise it when numbers.py finds more, and every file is
read again from the store.

A PDF is someone else's file and pdfium is C: each is read in a worker
process, so one that crashes or hangs it costs that file (``stuck``) and not
the run.
"""
from __future__ import annotations

import logging
import multiprocessing
from collections import Counter
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import psycopg
import pypdfium2

from src.infofin import numbers

logger = logging.getLogger(__name__)

READER = 1
#: A longer document is read at both ends: the cover and legal notice, the back page.
END_PAGES = 40
#: Seconds one document may take; the longest of a 5,200 sample took under one.
PATIENCE = 60
#: A batch is held in memory while it is read.
BATCH_BYTES, BATCH_FILES = 64_000_000, 200
#: Fewer characters than this is a scan: pictures of pages, no text to read.
SCAN = 100

READ, NO_TEXT, UNREADABLE, STUCK = "read", "no_text", "unreadable", "stuck"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS infofin.doc_read (
    file        text PRIMARY KEY,
    reader      smallint NOT NULL,
    status      text NOT NULL,
    pages       integer,
    chars       integer,
    read_at     timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS infofin.doc_number (
    file        text NOT NULL,
    kind        text NOT NULL,
    country     text NOT NULL,
    value       text NOT NULL,
    cue         text NOT NULL,
    times       integer NOT NULL,
    page        integer NOT NULL,
    PRIMARY KEY (file, kind, country, value)
);
CREATE INDEX IF NOT EXISTS doc_number_value_idx ON infofin.doc_number (value);
"""

_PENDING = """
SELECT f.file, f.bytes FROM infofin.file f
LEFT JOIN infofin.doc_read d ON d.file = f.file AND d.reader >= %(reader)s
WHERE f.status = 200 AND lower(right(f.file, 4)) = '.pdf' AND d.file IS NULL
  AND f.file > %(after)s
ORDER BY f.file LIMIT %(limit)s
"""


@dataclass
class Reading:
    """What one PDF gave."""

    status: str
    pages: int | None = None
    chars: int | None = None
    found: list[tuple[numbers.Number, int, int]] = field(default_factory=list)


def ensure_schema(conn: psycopg.Connection) -> None:
    """Create the two tables (idempotent; the schema exists)."""
    with conn.transaction():
        conn.execute(SCHEMA_SQL)


def _wanted(count: int) -> list[int]:
    if count <= 2 * END_PAGES:
        return list(range(count))
    return [*range(END_PAGES), *range(count - END_PAGES, count)]


def _text(document: pypdfium2.PdfDocument, index: int) -> str:
    page = document[index]
    textpage = page.get_textpage()
    try:
        return textpage.get_text_bounded()
    finally:
        textpage.close()
        page.close()


def read_pdf(data: bytes) -> Reading:
    """The numbers a PDF prints."""
    try:
        document = pypdfium2.PdfDocument(data)
        try:
            count = len(document)
            texts = [(index + 1, _text(document, index)) for index in _wanted(count)]
        finally:
            document.close()
    except Exception:  # noqa: BLE001  pylint: disable=broad-except  # damaged or under a password
        return Reading(UNREADABLE)
    chars = sum(len(text) for _, text in texts)
    return Reading(NO_TEXT if chars < SCAN else READ, count, chars, numbers.tally(texts))


class Readers:
    """Worker processes reading PDFs; one that crashes or hangs is replaced."""

    def __init__(self, workers: int, read=read_pdf, patience: float = PATIENCE,
                 lost=Reading(STUCK)) -> None:
        self._workers, self._read, self._patience = workers, read, patience
        self._lost = lost
        self._pool = self._start()

    def _start(self):
        return multiprocessing.get_context("spawn").Pool(self._workers)

    def __enter__(self) -> "Readers":
        return self

    def __exit__(self, *exc) -> None:
        self._pool.terminate()

    def read(self, documents: Iterable[tuple]) -> Iterator[tuple[str, Reading]]:
        """(file, reading) of each (file, what the reader takes), in order. A
        crash leaves its answer missing and a hang never gives one: both run
        out of patience and give ``lost``."""
        waits = [(file, self._pool.apply_async(self._read, given)) for file, *given in documents]
        stuck = False
        for file, wait in waits:
            try:
                yield file, wait.get(timeout=self._patience)
            except multiprocessing.TimeoutError:
                logger.warning("info-financière: %s crashed or hung the reader", file)
                stuck = True
                yield file, self._lost
        if stuck:
            self._pool.terminate()
            self._pool = self._start()


def pending(conn: psycopg.Connection, *, after: str = "",
            limit: int = 2000) -> list[tuple[str, int]]:
    """The next (file, bytes) this version has not read, in order after ``after``."""
    return conn.execute(_PENDING, {"reader": READER, "after": after, "limit": limit}).fetchall()


def batches(files: Iterable[tuple[str, int]]) -> Iterator[list[str]]:
    """Files grouped to at most BATCH_BYTES (a larger file alone) and BATCH_FILES."""
    batch: list[str] = []
    size = 0
    for file, length in files:
        if batch and (size + (length or 0) > BATCH_BYTES or len(batch) == BATCH_FILES):
            yield batch
            batch, size = [], 0
        batch.append(file)
        size += length or 0
    if batch:
        yield batch


def record(conn: psycopg.Connection, readings: list[tuple[str, Reading]]) -> None:
    """Keep the readings; a file read again gives up its earlier numbers."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("DELETE FROM infofin.doc_number WHERE file = ANY(%s)",
                    ([file for file, _ in readings],))
        cur.executemany(
            "INSERT INTO infofin.doc_read (file, reader, status, pages, chars) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (file) DO UPDATE SET "
            "reader = excluded.reader, status = excluded.status, "
            "pages = excluded.pages, chars = excluded.chars, "
            "read_at = now()",
            [(file, READER, r.status, r.pages, r.chars) for file, r in readings])
        cur.executemany(
            "INSERT INTO infofin.doc_number (file, kind, country, value, cue, times, page) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [(file, n.kind, n.country, n.value, n.cue, times, page)
             for file, r in readings for n, times, page in r.found])


def read_batch(conn: psycopg.Connection, store, readers: Readers, fetchers: ThreadPoolExecutor,
               files: list[str]) -> Counter:
    """Read one batch from the store and keep what it gave. A file the store
    does not give now is left for a later run."""
    kept = [(file, data) for file, data in zip(files, fetchers.map(store.get, files)) if data]
    readings = list(readers.read(kept))
    record(conn, readings)
    counts = Counter(r.status for _, r in readings)
    counts["numbers"] = sum(len(r.found) for _, r in readings)
    if len(kept) < len(files):
        counts["not_in_store"] = len(files) - len(kept)
    return counts
