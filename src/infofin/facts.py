"""What the filings state, read from the kept PDFs into tables.

Each kind of fact is read by one module of info-financiere-parser from the
filings of some types, once per version of the reader:

``share_count``   shares and voting rights, from the monthly notice
``shareholder``   who owns the company, from the annual reports' tables
``buyback``       the company's dealings in its own shares: liquidity contract
                  statements, buyback reports, programme descriptions

``infofin.doc_facts`` says which file was read for which kind, by which
version and with what outcome; the facts are in a table per kind, each with
the file and the page it stands on. Raise a kind's ``version`` when its
reader finds more: every file is read again, from the store, and its earlier
facts give way.

The files come from the object store (cache.py), never from DILA.
"""
from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial

import psycopg
import pypdfium2
from psycopg import sql
from psycopg.types.json import Jsonb
from infofin import buybacks, shareholders, voting_rights
from infofin.document import Document, NotReadable

from src.infofin import reading

logger = logging.getLogger(__name__)

#: Files asked of the object store at once.
FETCHERS = 6

READ, NOTHING, UNREADABLE, STUCK, FAILED = "read", "nothing", "unreadable", "stuck", "failed"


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
    except (NotReadable, pypdfium2.PdfiumError):  # damaged, or a page that will not load
        return Facts(UNREADABLE)
    except Exception:  # noqa: BLE001  pylint: disable=broad-except  # a reader's fault costs its file
        logger.exception("info-financière: a reader failed on one file")
        return Facts(FAILED)


def _share_counts(document: Document, title: str) -> dict[str, list[tuple]]:
    return {"share_count": [
        (seq, c.date, c.page, c.shares, c.votes_gross, c.votes_net, c.votes,
         c.shares_without_votes, c.consistent)
        for seq, c in enumerate(voting_rights.read(document, title))]}


def _shareholders(document: Document, _title: str) -> dict[str, list[tuple]]:
    tables, rows = [], []
    for seq, table in enumerate(shareholders.read(document)):
        total = table.total
        tables.append((seq, table.date, table.year, table.page, table.title or None,
                       total.shares if total else None, Jsonb(dict(table.checks)),
                       Jsonb(dict(table.notes)) if table.notes else None))
        rows.extend((seq, row_no, h.name, h.kind, h.group, h.shares, h.pct_capital, h.votes,
                     h.pct_votes, h.votes_gross, h.pct_votes_gross, h.votes_net, h.pct_votes_net,
                     list(h.notes) or None, h.consistent, h.page, h.text, h.party)
                    for row_no, h in enumerate(table.rows))
    return {"shareholder_table": tables, "shareholder": rows}


def _buybacks(document: Document, _title: str) -> dict[str, list[tuple]]:
    found = buybacks.read(document)
    if found.kind == "other" and not (found.positions or found.flows or found.transactions):
        return {}
    programme = found.programme
    return {
        "buyback": [(found.kind, found.broker, Jsonb([
            {"measure": c.measure, "side": c.side, "printed": c.printed, "found": c.found,
             "held": c.held, "page": c.page} for c in found.checks]))],
        "buyback_position": [(seq, p.role, p.date, p.shares, p.cash, p.currency, p.page, p.text)
                             for seq, p in enumerate(found.positions)],
        "buyback_flow": [(seq, f.side, f.start, f.end, f.shares, f.amount, f.trades, f.currency,
                          f.page, f.text) for seq, f in enumerate(found.flows)],
        "buyback_trade": [(seq, t.day, t.side, t.shares, t.price, t.amount, t.trades, t.currency,
                           t.venue, t.isin, t.lei, t.single, t.page)
                          for seq, t in enumerate(found.transactions)],
        "buyback_programme": [] if programme is None else [(
            programme.meeting, programme.max_percent, programme.max_shares, programme.max_price,
            programme.max_amount, programme.months, programme.held_shares,
            programme.held_percent, programme.page)],
    }


read_share_counts = partial(_opened, _share_counts)
read_shareholders = partial(_opened, _shareholders)
read_buybacks = partial(_opened, _buybacks)

KINDS: dict[str, Kind] = {
    "share_count": Kind(
        version=2, types=("006000",), read=read_share_counts,
        tables={"share_count": ("seq", "count_date", "page", "shares", "votes_gross", "votes_net",
                                "votes", "shares_without_votes", "consistent")}),
    "shareholder": Kind(
        version=2, types=("003000", "300005"), read=read_shareholders, pages=(20, 100_000),
        patience=300,
        tables={"shareholder_table": ("seq", "table_date", "table_year", "page", "title",
                                      "total_shares", "checks", "notes"),
                "shareholder": ("seq", "row_no", "name", "kind", "grp", "shares", "pct_capital",
                                "votes", "pct_votes", "votes_gross", "pct_votes_gross",
                                "votes_net", "pct_votes_net", "notes", "consistent", "page",
                                "text", "party")}),
    "buyback": Kind(
        version=4, read=read_buybacks, patience=120,
        types=("013001", "013002", "013003", "013004", "013005", "013006", "013007", "016000"),
        tables={"buyback": ("kind", "broker", "checks"),
                "buyback_position": ("seq", "role", "position_date", "shares", "cash", "currency",
                                     "page", "text"),
                "buyback_flow": ("seq", "side", "period_start", "period_end", "shares", "amount",
                                 "trades", "currency", "page", "text"),
                "buyback_trade": ("seq", "day", "side", "shares", "price", "amount", "trades",
                                  "currency", "venue", "isin", "lei", "single", "page"),
                "buyback_programme": ("meeting", "max_percent", "max_shares", "max_price",
                                      "max_amount", "months", "held_shares", "held_percent",
                                      "page")}),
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
CREATE TABLE IF NOT EXISTS infofin.shareholder_table (
    file          text NOT NULL,
    seq           smallint NOT NULL,
    table_date    date,
    table_year    smallint,
    page          integer NOT NULL,
    title         text,
    total_shares  numeric,
    checks        jsonb NOT NULL,
    notes         jsonb,
    PRIMARY KEY (file, seq)
);
CREATE TABLE IF NOT EXISTS infofin.shareholder (
    file             text NOT NULL,
    seq              smallint NOT NULL,
    row_no           smallint NOT NULL,
    name             text NOT NULL,
    kind             text NOT NULL,
    grp              text,
    shares           numeric,
    pct_capital      numeric,
    votes            numeric,
    pct_votes        numeric,
    votes_gross      numeric,
    pct_votes_gross  numeric,
    votes_net        numeric,
    pct_votes_net    numeric,
    notes            text[],
    consistent       boolean,
    page             integer NOT NULL,
    text             text,
    PRIMARY KEY (file, seq, row_no)
);
ALTER TABLE infofin.shareholder ADD COLUMN IF NOT EXISTS party text;
COMMENT ON TABLE infofin.shareholder IS
    'Who owns a company, row by row, from the share-ownership tables of its annual reports '
    '(info-financiere-parser). kind: holder, group, public, treasury, employees, other or total; '
    'grp names the group or concert a member is counted in: add only rows whose grp is null. '
    'consistent: the shares over the table''s total give the printed percentage. party: who a '
    'named row is, person, family or company, as its words show (null: they show none); '
    'persons and families never go to the graph.';
CREATE OR REPLACE VIEW infofin.company_shareholder AS
SELECT DISTINCT ON (e.company, coalesce(t.table_date, make_date(t.table_year, 12, 31)), lower(h.name))
       e.company, coalesce(t.table_date, make_date(t.table_year, 12, 31)) AS as_of,
       t.table_date IS NULL AS year_only, h.name, h.kind, h.grp, h.shares, h.pct_capital,
       coalesce(h.votes_gross, h.votes) AS votes, coalesce(h.pct_votes_gross, h.pct_votes) AS pct_votes,
       h.votes_net, h.pct_votes_net, h.consistent, t.checks, t.total_shares,
       h.file, h.page, u.agent, u.uin, u.transmitted, h.party
FROM infofin.shareholder h
JOIN infofin.shareholder_table t USING (file, seq)
JOIN infofin.unit u ON u.file = h.file
JOIN infofin.emitted e ON (e.agent, e.uin) = (u.agent, u.uin)
WHERE e.company IS NOT NULL AND (t.table_date IS NOT NULL OR t.table_year IS NOT NULL)
  AND h.kind <> 'total'
ORDER BY e.company, coalesce(t.table_date, make_date(t.table_year, 12, 31)), lower(h.name),
         (SELECT count(*) FROM jsonb_each(t.checks) c WHERE c.value = 'true') DESC,
         u.transmitted DESC NULLS LAST;
COMMENT ON VIEW infofin.company_shareholder IS
    'Who held each company, by date: one row per holder and date, from the latest filing whose '
    'table holds together best. Add only rows whose grp is null: a group''s members are within it.';
CREATE TABLE IF NOT EXISTS infofin.buyback (
    file    text PRIMARY KEY,
    kind    text NOT NULL,
    broker  text,
    checks  jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS infofin.buyback_position (
    file text NOT NULL, seq smallint NOT NULL, role text NOT NULL, position_date date,
    shares bigint, cash numeric, currency text, page integer NOT NULL, text text,
    PRIMARY KEY (file, seq)
);
CREATE TABLE IF NOT EXISTS infofin.buyback_flow (
    file text NOT NULL, seq smallint NOT NULL, side text NOT NULL, period_start date,
    period_end date, shares bigint, amount numeric, trades integer, currency text,
    page integer NOT NULL, text text,
    PRIMARY KEY (file, seq)
);
CREATE TABLE IF NOT EXISTS infofin.buyback_trade (
    file text NOT NULL, seq integer NOT NULL, day date NOT NULL, side text, shares bigint NOT NULL,
    price numeric, amount numeric, trades integer, currency text, venue text, isin text, lei text,
    single boolean NOT NULL, page integer NOT NULL,
    PRIMARY KEY (file, seq)
);
CREATE TABLE IF NOT EXISTS infofin.buyback_programme (
    file text PRIMARY KEY, meeting date, max_percent numeric, max_shares bigint,
    max_price numeric, max_amount numeric, months smallint, held_shares bigint,
    held_percent numeric, page integer NOT NULL
);
COMMENT ON TABLE infofin.buyback_trade IS
    'A company''s purchases and sales of its own shares, by day and venue (single = one trade of '
    'an annex, already in the day''s row: do not add both).';
CREATE OR REPLACE VIEW infofin.company_share_count AS
SELECT DISTINCT ON (e.company, c.count_date)
       e.company, c.count_date, c.shares, c.votes_gross, c.votes_net, c.votes,
       c.shares_without_votes, c.consistent, c.file, c.page, u.agent, u.uin, u.transmitted
FROM infofin.share_count c
JOIN infofin.unit u ON u.file = c.file
JOIN infofin.emitted e ON (e.agent, e.uin) = (u.agent, u.uin)
WHERE e.company IS NOT NULL AND c.count_date IS NOT NULL
  AND c.count_date <= coalesce(u.transmitted::date, c.count_date) + 7
ORDER BY e.company, c.count_date, c.consistent DESC NULLS LAST, u.transmitted DESC NULLS LAST, c.seq;
COMMENT ON VIEW infofin.company_share_count IS
    'Each company''s shares and votes, one row a date: the latest filing that states them. '
    'A date after the filing is a misprint and left out.';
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


def _storable(value):
    """A value as the store takes it: text without what UTF-8 cannot hold
    (a lone half of a UTF-16 pair, from a damaged font)."""
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    return value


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
                        copy.write_row((file, *map(_storable, row)))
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
