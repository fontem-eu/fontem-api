"""What the filings state, read from the kept PDFs into tables.

Each kind of fact is read by one module of info-financiere-parser from the
filings of some types, once per version of the reader:

``share_count``   shares and voting rights, from the monthly notice

``infofin.doc_facts`` says which file was read for which kind, by which
version and with what outcome; the facts are in a table per kind, each with
the file and the page it stands on. Raise a kind's ``version`` when its
reader finds more: every file is read again, from the store, and its earlier
facts give way.

The files come from the object store (cache.py), never from DILA.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial

import psycopg
from psycopg import sql
from infofin import voting_rights
from infofin.document import Document, NotReadable

from src.infofin import reading

#: Files asked of the object store at once.
FETCHERS = 6

READ, NOTHING, UNREADABLE, STUCK = "read", "nothing", "unreadable", "stuck"


@dataclass
class Facts:
    """What one filing gave: the rows of each table, without their file."""

    status: str
    rows: dict[str, list[tuple]] = field(default_factory=dict)


@dataclass(frozen=True)
class Kind:
    """A kind of fact: which filings state it, what reads them, where it goes."""

    version: int
    #: The AMF's codes of the filings that state it.
    types: tuple[str, ...]
    #: Reads a PDF and the title it was filed under. Runs in a worker process.
    read: Callable[[bytes, str], Facts]
    #: Its tables, with their columns after ``file``.
    tables: dict[str, tuple[str, ...]]
    #: The files read have at most, and at least, so many pages.
    pages: tuple[int, int] = (0, 100_000)
    #: Seconds one file may take.
    patience: float = 60


def _facts(rows: dict[str, list[tuple]]) -> Facts:
    return Facts(READ if any(rows.values()) else NOTHING, rows)


def _opened(read: Callable[[Document, str], dict[str, list[tuple]]], data: bytes,
            title: str) -> Facts:
    try:
        with Document(data) as document:
            return _facts(read(document, title))
    except NotReadable:
        return Facts(UNREADABLE)


def _share_counts(document: Document, title: str) -> dict[str, list[tuple]]:
    return {"share_count": [
        (seq, c.date, c.page, c.shares, c.votes_gross, c.votes_net, c.votes,
         c.shares_without_votes, c.consistent)
        for seq, c in enumerate(voting_rights.read(document, title))]}


read_share_counts = partial(_opened, _share_counts)

KINDS: dict[str, Kind] = {
    "share_count": Kind(
        version=1, types=("006000",), read=read_share_counts,
        tables={"share_count": ("seq", "count_date", "page", "shares", "votes_gross", "votes_net",
                                "votes", "shares_without_votes", "consistent")}),
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS infofin.doc_facts (
    file        text NOT NULL,
    kind        text NOT NULL,
    version     smallint NOT NULL,
    status      text NOT NULL,
    facts       integer NOT NULL,
    read_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (file, kind)
);
CREATE TABLE IF NOT EXISTS infofin.share_count (
    file                  text NOT NULL,
    seq                   smallint NOT NULL,
    count_date            date,
    page                  smallint NOT NULL,
    shares                bigint,
    votes_gross           bigint,
    votes_net             bigint,
    votes                 bigint,
    shares_without_votes  bigint,
    consistent            boolean,
    PRIMARY KEY (file, seq)
);
COMMENT ON TABLE infofin.share_count IS
    'Shares and voting rights a company states in its monthly notice (AMF general regulation, '
    'article 223-16). votes_gross counts every vote (theoretical), votes_net those that can be '
    'cast (exercisable); votes is a count the notice does not say which of the two it is. '
    'consistent: net no more than gross, no more than two votes a share.';
CREATE OR REPLACE VIEW infofin.company_share_count AS
SELECT DISTINCT ON (e.company, c.count_date)
       e.company, c.count_date, c.shares, c.votes_gross, c.votes_net, c.votes,
       c.shares_without_votes, c.consistent, c.file, c.page, u.agent, u.uin, u.transmitted
FROM infofin.share_count c
JOIN infofin.unit u ON u.file = c.file
JOIN infofin.emitted e ON (e.agent, e.uin) = (u.agent, u.uin)
WHERE e.company IS NOT NULL AND c.count_date IS NOT NULL
ORDER BY e.company, c.count_date, c.consistent DESC NULLS LAST, u.transmitted DESC NULLS LAST, c.seq;
COMMENT ON VIEW infofin.company_share_count IS
    'Each company''s shares and votes, one row a date: the latest filing that states them.';
"""

_PENDING = """
SELECT f.file, f.bytes, min(u.title) AS title
FROM infofin.file f
JOIN infofin.unit u ON u.file = f.file AND u.type_codes && %(types)s
LEFT JOIN infofin.doc_facts d ON d.file = f.file AND d.kind = %(kind)s AND d.version >= %(version)s
LEFT JOIN infofin.doc_read r ON r.file = f.file
WHERE f.status = 200 AND lower(right(f.file, 4)) = '.pdf' AND d.file IS NULL AND f.file > %(after)s
  AND coalesce(r.pages, %(least)s) BETWEEN %(least)s AND %(most)s
GROUP BY f.file, f.bytes
ORDER BY f.file LIMIT %(limit)s
"""


def ensure_schema(conn: psycopg.Connection) -> None:
    """Create the tables and the view (idempotent; the schema exists)."""
    with conn.transaction():
        conn.execute(SCHEMA_SQL)


def pending(conn: psycopg.Connection, name: str, *, after: str = "",
            limit: int = 2000) -> list[tuple[str, int, str]]:
    """The next (file, bytes, title) this kind's version has not read."""
    kind = KINDS[name]
    return conn.execute(_PENDING, {
        "kind": name, "version": kind.version, "types": list(kind.types), "after": after,
        "least": kind.pages[0], "most": kind.pages[1], "limit": limit}).fetchall()


def record(conn: psycopg.Connection, name: str, readings: list[tuple[str, Facts]]) -> None:
    """Keep what the files gave; a file read again gives up its earlier facts."""
    kind = KINDS[name]
    files = [file for file, _ in readings]
    with conn.transaction(), conn.cursor() as cur:
        for table, columns in kind.tables.items():
            into = sql.Identifier("infofin", table)
            cur.execute(sql.SQL("DELETE FROM {} WHERE file = ANY(%s)").format(into), (files,))
            names = sql.SQL(", ").join(map(sql.Identifier, ("file", *columns)))
            with cur.copy(sql.SQL("COPY {} ({}) FROM STDIN").format(into, names)) as copy:
                for file, facts in readings:
                    for row in facts.rows.get(table, []):
                        copy.write_row((file, *row))
        cur.executemany(
            "INSERT INTO infofin.doc_facts (file, kind, version, status, facts) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (file, kind) DO UPDATE SET "
            "version = excluded.version, status = excluded.status, facts = excluded.facts, "
            "read_at = now()",
            [(file, name, kind.version, facts.status, sum(map(len, facts.rows.values())))
             for file, facts in readings])


def _tally(name: str, readings: list[tuple[str, Facts]], missing: int) -> Counter:
    counts = Counter(f"{name} {facts.status}" for _, facts in readings)
    counts[f"{name} facts"] = sum(len(rows) for _, facts in readings
                                  for rows in facts.rows.values())
    if missing:
        counts[f"{name} not_in_store"] = missing
    return counts


def read_all(conn: psycopg.Connection, store, name: str, *, max_reads: int,
             readers: int) -> Iterator[Counter]:
    """Read up to ``max_reads`` files of a kind; what each batch gave."""
    kind = KINDS[name]
    after, left = "", max_reads
    workers = reading.Readers(readers, read=kind.read, patience=kind.patience, lost=Facts(STUCK))
    with workers, ThreadPoolExecutor(FETCHERS) as pool:
        while left > 0 and (page := pending(conn, name, after=after, limit=min(2000, left))):
            after, left = page[-1][0], left - len(page)
            titles = {file: title or "" for file, _, title in page}
            for files in reading.batches([(file, size) for file, size, _ in page]):
                kept = [(file, data, titles[file])
                        for file, data in zip(files, pool.map(store.get, files)) if data]
                readings = list(workers.read(kept))
                record(conn, name, readings)
                yield _tally(name, readings, len(files) - len(kept))
