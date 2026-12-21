"""What info-financière's filings state, read once each into the stats store.

The filings are real: SII's notice of January 2009, Atland's of November 2024.
How each is read is info-financiere-parser's business and tested there.
"""
# pylint: disable=redefined-outer-name
from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

import psycopg
import pytest

from src.etl import load_info_financiere as job
from src.infofin import cache, facts, graph, index
from tests.test_infofin_numbers import _Store
from tests.test_ted_notices import DSN, needs_db

FILINGS = Path(__file__).resolve().parent / "fixtures" / "infofin" / "filings"
SII = (FILINGS / "sii-2009.pdf").read_bytes()
ATLAND = (FILINGS / "atland-2024.pdf").read_bytes()
COUNTS = facts.KINDS["share_count"]


def test_a_notice_gives_its_count_as_a_row():
    got = facts.read_share_counts(SII, "")
    assert got.status == "read"
    assert got.rows == {"share_count": [
        (0, date(2009, 1, 30), 1, 20_000_000, 32_091_086, 31_443_118, None, None, True)]}


def test_a_filing_without_a_count_and_one_that_does_not_open_say_so():
    blank = (FILINGS.parent.parent / "amf" / "226C2162.pdf").read_bytes()
    assert facts.read_share_counts(b"junk", "").status == "unreadable"
    assert facts.read_share_counts(blank, "").status in ("nothing", "read")


@pytest.fixture
def conn():
    """A store with two notices, a press release and a file DILA lacks."""
    with psycopg.connect(DSN, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS infofin CASCADE")
        index.ensure_schema(connection)
        cache.ensure_schema(connection)
        graph.ensure_schema(connection)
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


def _counts(conn) -> list[tuple]:
    return conn.execute("SELECT file, count_date::text, shares FROM infofin.share_count "
                        "ORDER BY 1, 2").fetchall()


@needs_db
def test_each_filing_of_a_kind_is_read_once_per_version(conn, monkeypatch):
    store = _Store({"A/1.pdf": SII, "A/2.pdf": ATLAND, "A/3.pdf": SII})
    monkeypatch.setattr(cache.Cache, "from_env", classmethod(lambda cls: store))
    counts = job.step_facts(conn, kinds=["share_count"], max_reads=100, readers=1)
    assert counts["share_count read"] == 2 and store.asked == ["A/1.pdf", "A/2.pdf"]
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
