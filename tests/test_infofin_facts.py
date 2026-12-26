"""What info-financière's filings state, read once each into the stats store.

The filings are real: SII's notice of January 2009, Atland's of November 2024,
Lafuma's liquidity contract statement of 2012, NRJ's buybacks of June 2011,
Safran's of July 2025 (dates written month first) and Micropole's buyback
programme of 2010, and the owners' table of Dassault Systèmes' reference
document for 2010.
How each is read is info-financiere-parser's business and tested there.
"""
# pylint: disable=redefined-outer-name
from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

import psycopg
import psycopg.rows
import pytest

from src.data.company_capital import company_capital
from src.etl import load_info_financiere as job
from src.infofin import cache, facts, graph, index, reading
from tests.test_infofin_numbers import _Store
from tests.test_ted_notices import DSN, needs_db

FILINGS = Path(__file__).resolve().parent / "fixtures" / "infofin" / "filings"
SII = (FILINGS / "sii-2009.pdf").read_bytes()
ATLAND = (FILINGS / "atland-2024.pdf").read_bytes()
COUNTS = facts.KINDS["share_count"]


def filing(name: str) -> bytes:
    """A real filing's PDF."""
    return (FILINGS / f"{name}.pdf").read_bytes()


def test_a_notice_gives_its_count_as_a_row():
    got = facts.read_share_counts(SII, "")
    assert got.status == "read"
    assert got.rows == {"share_count": [
        (0, date(2009, 1, 30), 1, 20_000_000, 32_091_086, 31_443_118, None, None, True)]}


def test_a_filing_without_a_count_and_one_that_does_not_open_say_so():
    blank = (FILINGS.parent.parent / "amf" / "226C2162.pdf").read_bytes()
    assert facts.read_share_counts(b"junk", "").status == "unreadable"
    assert facts.read_share_counts(blank, "").status in ("nothing", "read")


def test_a_liquidity_statement_gives_its_positions_and_broker():
    got = facts.read_buybacks(filing("lafuma-2013"), "")
    assert got.status == "read"
    assert got.rows["buyback"][0][:2] == ("liquidity", "Kepler Capital Markets")
    assert [row[:5] for row in got.rows["buyback_position"]] == [
        (0, "current", date(2012, 12, 31), 5812, 54746.36), (1, "previous", None, 7014, 31564.59)]


def test_a_buyback_report_gives_a_row_a_day():
    rows = facts.read_buybacks(filing("nrj-2011"), "").rows["buyback_trade"]
    assert len(rows) == 5
    assert rows[0][:5] == (0, date(2011, 6, 6), None, 60288, 8.703)


def test_days_written_month_first_are_those_of_the_week_reported():
    """7/1/2025 to 7/4/2025: 1 to 4 July, not the 7th of January to April (parser 0.3.2)."""
    rows = facts.read_buybacks(filing("safran-2025"), "").rows["buyback_trade"]
    assert sorted({row[1] for row in rows}) == [date(2025, 7, day) for day in (1, 2, 3, 4)]


def test_a_programme_gives_its_terms():
    got = facts.read_buybacks(filing("micropole-programme-2010"), "").rows
    assert got["buyback"][0][0] == "programme"
    assert got["buyback_programme"] == [
        (date(2009, 6, 12), 7.1, 2_000_000, 1.3, 2_600_000, 18, 22_460, 0.07, 2)]


def test_an_annual_reports_owners_table_gives_a_table_a_date_and_a_row_a_holder():
    got = facts.read_shareholders(filing("dassault-systemes-2010"), "").rows
    assert [row[1:4] for row in got["shareholder_table"]] == [
        (date(2010, 12, 31), 2010, 1), (date(2009, 12, 31), 2009, 1), (date(2008, 12, 31), 2008, 1)]
    gimd = got["shareholder"][0]
    assert gimd[:7] == (0, 0, "Groupe Industriel Marcel Dassault", "holder", None, 51_887_334,
                        42.76)


def _page_will_not_load(_document, _title):
    raise facts.pypdfium2.PdfiumError("Failed to load page.")


def _reader_fault(_document, _title):
    raise KeyError("a reader's fault")


def test_a_page_that_will_not_load_or_a_readers_fault_costs_only_its_file():
    """Prod, 2026-12-21: one annual report's page would not load and stopped the run."""
    assert facts._opened(_page_will_not_load, SII, "").status == "unreadable"  # pylint: disable=protected-access
    assert facts._opened(_reader_fault, SII, "").status == "failed"  # pylint: disable=protected-access


def test_a_notice_with_nothing_to_give_has_no_rows():
    assert facts.read_buybacks(SII, "").status == "nothing"


@pytest.fixture
def conn():
    """A store with two notices, a press release and a file DILA lacks."""
    with psycopg.connect(DSN, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS infofin CASCADE")
        index.ensure_schema(connection)
        cache.ensure_schema(connection)
        graph.ensure_schema(connection)
        reading.ensure_schema(connection)
        facts.ensure_schema(connection)
        for file, code, status in (("A/1.pdf", "006000", 200), ("A/2.pdf", "006000", 200),
                                   ("A/3.pdf", "001006", 200), ("A/4.pdf", "006000", 404)):
            connection.execute(
                "INSERT INTO infofin.unit (agent, uin, title, type_code, type_codes, file, "
                "transmitted, raw) "
                "VALUES ('A', %s, 'Droits de vote', %s, %s, %s, '2024-12-09', '{}')",
                (file, code, [code], file))
            connection.execute("INSERT INTO infofin.file (file, status, bytes) VALUES (%s, %s, 9)",
                               (file, status))
        yield connection


@needs_db
def test_buyback_rows_are_kept_and_read_again_with_a_new_version(conn, monkeypatch):
    conn.execute("UPDATE infofin.unit SET type_code = '013004', type_codes = ARRAY['013004'] "
                 "WHERE file IN ('A/1.pdf', 'A/2.pdf')")
    store = _Store({"A/1.pdf": filing("lafuma-2013"), "A/2.pdf": filing("nrj-2011")})
    monkeypatch.setattr(cache.Cache, "from_env", classmethod(lambda cls: store))
    counts = job.step_facts(conn, kinds=["buyback"], max_reads=100, readers=1)
    assert counts["buyback read"] == 2
    kept = conn.execute("SELECT file, kind, broker FROM infofin.buyback ORDER BY 1").fetchall()
    assert kept == [("A/1.pdf", "liquidity", "Kepler Capital Markets"),
                    ("A/2.pdf", "transactions", None)]
    assert conn.execute("SELECT count(*) FROM infofin.buyback_trade").fetchone()[0] == 5
    positions = conn.execute("SELECT role, shares FROM infofin.buyback_position ORDER BY seq")
    assert positions.fetchall() == [("current", 5812), ("previous", 7014)]
    buyback = facts.KINDS["buyback"]
    monkeypatch.setitem(facts.KINDS, "buyback", replace(buyback, version=buyback.version + 1))
    store.kept["A/2.pdf"] = b"junk"
    job.step_facts(conn, kinds=["buyback"], max_reads=100, readers=1)
    assert conn.execute("SELECT count(*) FROM infofin.buyback_trade").fetchone()[0] == 0


@needs_db
def test_a_companys_holders_by_date_from_its_reports(conn, monkeypatch):
    company = "b0f5a7d1-0000-5000-8000-000000000001"
    conn.execute("UPDATE infofin.unit SET type_code = '003000', type_codes = ARRAY['003000'] "
                 "WHERE file = 'A/1.pdf'")
    conn.execute("INSERT INTO infofin.doc_read (file, reader, status, pages, chars) "
                 "VALUES ('A/1.pdf', 1, 'read', 200, 100000)")
    conn.execute("INSERT INTO infofin.emitted (agent, uin, digest, company) "
                 "VALUES ('A', 'A/1.pdf', 'x', %s)", (company,))
    store = _Store({"A/1.pdf": filing("dassault-systemes-2010")})
    monkeypatch.setattr(cache.Cache, "from_env", classmethod(lambda cls: store))
    counts = job.step_facts(conn, kinds=["shareholder"], max_reads=10, readers=1)
    assert counts["shareholder read"] == 1
    rows = conn.execute("SELECT as_of::text, name, shares, pct_capital "
                        "FROM infofin.company_shareholder "
                        "WHERE company = %s AND name LIKE 'Groupe Industriel%%' ORDER BY 1",
                        (company,)).fetchall()
    assert [(day, shares) for day, _, shares, _ in rows] == [
        ("2008-12-31", 51_887_334), ("2009-12-31", 51_887_334), ("2010-12-31", 51_887_334)]


@needs_db
def test_text_a_damaged_font_gives_is_still_stored(conn):
    """Prod, 2026-12-22: a lone half of a UTF-16 pair stopped the run."""
    facts.record(conn, "buyback", [("A/1.pdf", facts.Facts("read", {
        "buyback": [("liquidity", "Broker \udc9d SA", facts.Jsonb([]))]}))])
    assert conn.execute("SELECT broker FROM infofin.buyback").fetchone()[0] == "Broker ? SA"


def _counts(conn) -> list[tuple]:
    return conn.execute("SELECT file, count_date::text, shares FROM infofin.share_count "
                        "ORDER BY 1, 2").fetchall()


@needs_db
def test_each_filing_of_a_kind_is_read_once_per_version(conn, monkeypatch):
    store = _Store({"A/1.pdf": SII, "A/2.pdf": ATLAND, "A/3.pdf": SII})
    monkeypatch.setattr(cache.Cache, "from_env", classmethod(lambda cls: store))
    counts = job.step_facts(conn, kinds=["share_count"], max_reads=100, readers=1)
    assert counts["share_count read"] == 2
    assert store.asked == ["A/1.pdf", "A/2.pdf"]
    assert _counts(conn) == [("A/1.pdf", "2009-01-30", 20_000_000),
                             ("A/2.pdf", "2024-11-30", 4_460_802)]
    store.asked.clear()
    job.step_facts(conn, kinds=["share_count"], max_reads=100, readers=1)
    assert not store.asked
    # A newer reader reads all again, and what it no longer finds goes.
    monkeypatch.setitem(facts.KINDS, "share_count", replace(COUNTS, version=COUNTS.version + 1))
    store.kept["A/1.pdf"] = b"junk"
    again = job.step_facts(conn, kinds=["share_count"], max_reads=100, readers=1)
    assert (again["share_count read"], again["share_count unreadable"]) == (1, 1)
    assert _counts(conn) == [("A/2.pdf", "2024-11-30", 4_460_802)]


@needs_db
def test_a_companys_counts_are_one_a_date_the_latest_filing_first(conn):
    company = "b0f5a7d1-0000-5000-8000-000000000001"
    for file, day, shares, sent in (("A/1.pdf", "2024-11-30", 10_000, "2024-12-05"),
                                    ("A/2.pdf", "2024-11-30", 10_500, "2024-12-09")):
        conn.execute("UPDATE infofin.unit SET transmitted = %s WHERE file = %s", (sent, file))
        conn.execute("INSERT INTO infofin.emitted (agent, uin, digest, company) "
                     "VALUES ('A', %s, 'x', %s)", (file, company))
        conn.execute("INSERT INTO infofin.share_count (file, seq, count_date, page, shares, "
                     "votes, consistent) VALUES (%s, 0, %s, 1, %s, %s, true)",
                     (file, day, shares, shares))
    rows = conn.execute("SELECT company, count_date::text, shares, file "
                        "FROM infofin.company_share_count").fetchall()
    assert rows == [(company, "2024-11-30", 10_500, "A/2.pdf")]


@needs_db
def test_the_api_reader_reads_every_table_and_view_of_the_schema():
    """The API reads a company's capital as fontem_reader (src/data/company_capital.py):
    the tables the loader's first step makes, and those later steps make."""
    with psycopg.connect(DSN, autocommit=True) as connection:
        connection.execute("""DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fontem_reader') THEN
                CREATE ROLE fontem_reader NOLOGIN;
            END IF; END $$""")
        connection.execute("DROP SCHEMA IF EXISTS infofin CASCADE")
        index.ensure_schema(connection)
        cache.ensure_schema(connection)
        graph.ensure_schema(connection)
        reading.ensure_schema(connection)
        facts.ensure_schema(connection)
        connection.execute("SET ROLE fontem_reader")
        try:
            for relation in ("infofin.unit", "infofin.emitted", "infofin.company_share_count",
                             "infofin.company_shareholder", "infofin.buyback_trade",
                             "infofin.buyback_flow", "infofin.buyback_programme",
                             "infofin.buyback_position"):
                assert connection.execute(f"SELECT count(*) FROM {relation}").fetchone() == (0,)
        finally:
            connection.execute("RESET ROLE")


class _Reader:
    """The stats source the API passes company_capital, over the test store."""
    configured = True

    def __init__(self, connection):
        self.connection = connection

    def read_rows(self, sql, params):
        with self.connection.cursor(row_factory=psycopg.rows.dict_row) as cur:
            return cur.execute(sql, params).fetchall()


@needs_db
def test_a_dates_owners_table_is_one_filings_as_printed(conn):
    """Two reports restate 2021, spelling its holders their own ways: the page shows
    one of them, the one whose checks hold, not a mix of both."""
    for uin, company in (("A/1.pdf", "co"), ("A/2.pdf", "co")):
        conn.execute("INSERT INTO infofin.emitted (agent, uin, digest, company) "
                     "VALUES ('A', %s, 'd', %s)", (uin, company))
    conn.execute("UPDATE infofin.unit SET transmitted = '2023-04-01' WHERE file = 'A/2.pdf'")
    for file, checks, rows in (
            ("A/1.pdf", '{"sum": true, "pct": true}',
             [("BOLD Business Opportunities for L'Oréal Development", "holder", 6.0),
              ("Flottant", "public", 94.0)]),
            ("A/2.pdf", '{"sum": false, "pct": true}',
             [("BOLD Business Opportunities for L’Oréal Development", "holder", 5.91),
              ("Public", "public", 80.0)])):
        conn.execute("INSERT INTO infofin.shareholder_table (file, seq, table_date, page, checks, "
                     "total_shares) VALUES (%s, 0, '2021-12-31', 7, %s, 1000)", (file, checks))
        for row_no, (name, kind, pct) in enumerate(rows):
            conn.execute("INSERT INTO infofin.shareholder (file, seq, row_no, name, kind, "
                         "pct_capital, page) VALUES (%s, 0, %s, %s, %s, %s, 7)",
                         (file, row_no, name, kind, pct))
    tables = company_capital(_Reader(conn), ["co"])["owners_tables"]
    assert [t["date"] for t in tables] == ["2021-12-31"]
    assert [(r["name"], r["pct_capital"]) for r in tables[0]["rows"]] == [
        ("Flottant", 94.0), ("BOLD Business Opportunities for L'Oréal Development", 6.0)]
    assert tables[0]["url"].endswith("A/1.pdf#page=7")
