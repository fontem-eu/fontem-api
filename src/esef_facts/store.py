"""The ``esef`` schema of the stats store: every fact of every ESEF report.

The graph's FinancialYear carries a summary of each report (load_eu_listings).
This schema keeps everything the report tags, so a figure nobody has asked
for yet is a query rather than a re-processing of 22k reports (owner,
2026-12-05: "pull all that is relevant").

Tables:

``esef.report``  one row per report: its URL on filings.xbrl.org, the
                 filer's LEI, the period end, the country it was filed in,
                 its number for that period (``seq``: the ``/0/``, ``/1/``
                 of its URL; a later number is a later filing), the
                 currency of its amounts, its fact count, the taxonomies
                 (``namespaces``: prefix -> URI, the IFRS version included;
                 ``taxonomy``: the filer's extension schema) and
                 ``is_primary``: the one report per (LEI, period end) to
                 read, the latest filing.
``esef.fact``    one row per fact: ``concept`` (``ifrs-full:Revenue``, or a
                 filer's own ``lvmh:...``), ``kind`` (n number, t text,
                 b text block: a note, HTML as reported), ``value`` as
                 reported and ``value_num`` for numbers, ``unit``
                 (``iso4217:EUR``, ``xbrli:shares``...), ``decimals``
                 (NULL when not given or INF), ``period_start`` (NULL for an
                 instant) and ``period_end`` (the last day covered), ``dims``
                 (the other dimensions, e.g. ComponentsOfEquityAxis), ``lang``.
``esef.primary_fact``  a view: the facts of primary reports only, as each
                 report gives them. A report repeats the year before (its
                 comparatives, sometimes restated) and may tag a figure
                 twice, so a figure can appear here more than once.
``esef.latest_fact``   a view: each figure once (filer, concept, period,
                 dimensions, unit, language), as the latest primary report
                 gives it. Read this one.

Files come from esef-data-fetcher's ``facts/`` tree (one gzipped JSON-lines
file per report, header first). A report never changes once published, so
a file whose URL, format and fact count are already loaded is skipped; a new
format reloads it in one transaction.
"""
from __future__ import annotations

import gzip
import json
import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

import psycopg
from psycopg.types.json import Jsonb

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS esef;
CREATE TABLE IF NOT EXISTS esef.report (
    report_id   integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    url         text NOT NULL UNIQUE,
    lei         text NOT NULL,
    period_end  date,
    country     text,
    seq         integer NOT NULL DEFAULT 0,
    currency    text,
    facts       integer NOT NULL,
    namespaces  jsonb NOT NULL DEFAULT '{}',
    taxonomy    jsonb NOT NULL DEFAULT '[]',
    format      integer NOT NULL,
    is_primary  boolean NOT NULL DEFAULT false,
    loaded_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS report_lei_period_idx ON esef.report (lei, period_end);
CREATE TABLE IF NOT EXISTS esef.fact (
    report_id    integer NOT NULL REFERENCES esef.report ON DELETE CASCADE,
    lei          text NOT NULL,
    concept      text NOT NULL,
    kind         char(1) NOT NULL,
    value        text,
    value_num    numeric,
    unit         text,
    decimals     integer,
    period_start date,
    period_end   date,
    dims         jsonb,
    lang         text
);
CREATE INDEX IF NOT EXISTS fact_report_idx ON esef.fact (report_id);
CREATE INDEX IF NOT EXISTS fact_lei_concept_idx ON esef.fact (lei, concept, period_end);
CREATE INDEX IF NOT EXISTS fact_concept_period_idx ON esef.fact (concept, period_end);
CREATE OR REPLACE VIEW esef.primary_fact AS
    SELECT f.* FROM esef.fact f JOIN esef.report r USING (report_id) WHERE r.is_primary;
-- Each figure once. The latest report wins (it restates the comparatives it
-- repeats); within a report, the more precise copy (decimals; NULL is exact).
-- A filter on these key columns reaches the fact indexes through DISTINCT ON.
CREATE OR REPLACE VIEW esef.latest_fact AS
    SELECT DISTINCT ON (f.lei, f.concept, f.kind, f.period_start, f.period_end, f.dims,
                        f.unit, f.lang) f.*
    FROM esef.fact f JOIN esef.report r USING (report_id) WHERE r.is_primary
    ORDER BY f.lei, f.concept, f.kind, f.period_start, f.period_end, f.dims, f.unit, f.lang,
             r.period_end DESC, f.decimals DESC NULLS FIRST, f.value;
COMMENT ON TABLE esef.report IS
    'ESEF annual financial reports, from filings.xbrl.org (XBRL International).';
COMMENT ON TABLE esef.fact IS
    'Every fact of every ESEF report, as tagged; text blocks as reported (HTML).';
-- The Data Studio's and the assistant's read-only role.
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fontem_reader') THEN
        GRANT USAGE ON SCHEMA esef TO fontem_reader;
        GRANT SELECT ON ALL TABLES IN SCHEMA esef TO fontem_reader;
    END IF;
END $$;
"""

# The latest filing for each (LEI, period end) is the one to read: the
# highest number, then the fuller report (a second language version of the
# same filing has fewer facts tagged), then the URL, so the choice is stable.
PRIMARY_SQL = """
UPDATE esef.report r SET is_primary = (r.report_id = p.report_id)
FROM (SELECT DISTINCT ON (lei, period_end) report_id, lei, period_end
      FROM esef.report ORDER BY lei, period_end, seq DESC, facts DESC, url) p
WHERE r.lei = p.lei AND r.period_end IS NOT DISTINCT FROM p.period_end
  AND r.is_primary IS DISTINCT FROM (r.report_id = p.report_id)
"""

FACT_COLUMNS = ("report_id", "lei", "concept", "kind", "value", "value_num", "unit",
                "decimals", "period_start", "period_end", "dims", "lang")


@dataclass(frozen=True)
class Header:  # pylint: disable=too-many-instance-attributes
    """A facts file's first line."""
    format: int
    url: str
    lei: str
    period_end: str | None
    country: str | None
    currency: str | None
    facts: int
    namespaces: dict[str, Any]
    taxonomy: list[Any]

    @property
    def seq(self) -> int:
        """The filing's number for its period: the URL's ``/<n>/``."""
        parts = urlparse(self.url).path.strip("/").split("/")
        try:
            return int(parts[4])
        except (IndexError, ValueError):
            return 0


def read_header(path: Path) -> Header:
    """The header of a facts file."""
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return _header(json.loads(fh.readline()))


def _header(raw: dict[str, Any]) -> Header:
    return Header(format=int(raw["format"]), url=raw["url"], lei=raw["lei"],
                  period_end=raw.get("period_end"), country=raw.get("country"),
                  currency=raw.get("currency"), facts=int(raw["facts"]),
                  namespaces=raw.get("namespaces") or {}, taxonomy=raw.get("taxonomy") or [])


def _number(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        num = Decimal(str(value))
    except InvalidOperation:
        return None
    return num if num.is_finite() else None


def _decimals(value: Any) -> int | None:
    """xBRL decimals: an integer, or INF (exact), or absent; INF and absent
    are both stored as NULL."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value))
    except ValueError:
        return None


def fact_row(report_id: int, lei: str, line: dict[str, Any]) -> tuple:
    """One facts-file line as an esef.fact row (FACT_COLUMNS order)."""
    kind = line.get("k") or "t"
    value = line.get("v")
    return (report_id, lei, line["c"], kind,
            None if value is None else str(value),
            _number(value) if kind == "n" else None,
            line.get("u"), _decimals(line.get("d")),
            line.get("s"), line.get("e"),
            json.dumps(line["x"], ensure_ascii=False, sort_keys=True) if line.get("x") else None,
            line.get("l"))


def _lines(path: Path) -> Iterator[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        fh.readline()
        for raw in fh:
            if raw.strip():
                yield json.loads(raw)


def ensure_schema(conn: psycopg.Connection) -> None:
    """Create the schema, tables, view and grants (idempotent)."""
    with conn.transaction():
        conn.execute(SCHEMA_SQL)


def load_file(conn: psycopg.Connection, path: Path) -> str:
    """Load one report's facts. Returns "current" when that report is
    already loaded in this format with this many facts, else "loaded"."""
    header = read_header(path)
    row = conn.execute("SELECT report_id, format, facts FROM esef.report WHERE url = %s",
                       (header.url,)).fetchone()
    if row and row[1] == header.format and row[2] == header.facts:
        return "current"
    with conn.transaction():
        if row:
            conn.execute("DELETE FROM esef.report WHERE report_id = %s", (row[0],))
        report_id = conn.execute(
            "INSERT INTO esef.report (url, lei, period_end, country, seq, currency, facts, "
            "namespaces, taxonomy, format) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "RETURNING report_id",
            (header.url, header.lei, header.period_end, header.country, header.seq,
             header.currency, header.facts, Jsonb(header.namespaces), Jsonb(header.taxonomy),
             header.format)).fetchone()[0]
        written = 0
        with conn.cursor().copy(
                f"COPY esef.fact ({', '.join(FACT_COLUMNS)}) FROM STDIN") as copy:
            for line in _lines(path):
                copy.write_row(fact_row(report_id, header.lei, line))
                written += 1
        if written != header.facts:
            raise ValueError(f"{path}: header says {header.facts} facts, the file has {written}")
    return "loaded"


def mark_primary(conn: psycopg.Connection) -> int:
    """Recompute is_primary for every (LEI, period end); returns the rows
    whose flag changed."""
    with conn.transaction():
        return conn.execute(PRIMARY_SQL).rowcount


def counts(conn: psycopg.Connection) -> dict[str, int]:
    """Reports, primary reports and filers held."""
    reports, primary, filers = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE is_primary), count(DISTINCT lei) "
        "FROM esef.report").fetchone()
    return {"reports": reports, "primary": primary, "filers": filers}
