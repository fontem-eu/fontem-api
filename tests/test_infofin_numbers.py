"""The official numbers info-financière's PDFs print: found, checked, kept.

The phrasings are taken from filed documents (sample of 5,200, 2026-12-21).
"""
# pylint: disable=redefined-outer-name
from __future__ import annotations

import os
import time

import psycopg
import pytest

from src.etl import load_info_financiere as job
from src.infofin import cache, index, numbers, reading
from tests.test_ted_notices import DSN, needs_db

ORANGE = ("register", "FRA", "380129866")


def found(text: str) -> list[tuple[str, str, str]]:
    """(kind, country, value) of a text's numbers."""
    return [(n.kind, n.country, n.value) for n in numbers.numbers_in(text)]


@pytest.mark.parametrize("text, want", [
    ("RCS Paris 380 129 866", ORANGE),
    ("380 129 866 RCS Paris", ORANGE),
    ("380.129.866 - R.C.S. PARIS", ORANGE),
    ("RCS Paris B 380\u00a0129\u202f866", ORANGE),
    ("immatricul\u00e9e au registre du commerce et des soci\u00e9t\u00e9s de Paris\n"
     "sous le num\u00e9ro 380 129 866", ORANGE),
    ("SIRET 380 129 866 46850", ORANGE),
    ("TVA intracommunautaire FR 89 380129866", ORANGE),
    # the share capital runs into the number: the nine digits beside "RCS" count
    ("S.A. au capital de 82 500 000 380 129 866 RCS Paris", ORANGE),
    ("R.C.S. Luxembourg) sous le num\u00e9ro B248018", ("register", "LUX", "B248018")),
    ("BTW BE 0403.199.702 RPR Brussel", ("register", "BEL", "0403.199.702")),
    ("UBS AG, CHE-101.329.561", ("register", "CHE", "CHE-101.329.561")),
    ("Chamber of Commerce Amsterdam No. 33215278", ("register", "NLD", "33215278")),
    ("Amtsgericht Frankfurt am Main, HRB 32283", ("register", "DEU", "HRB 32283")),
    ("registered in Jersey (number 127061)", ("register", "JEY", "127061")),
    ("registered in England and Wales under number 07687148", ("register", "GBR", "07687148")),
    ("registered number SC090312", ("register", "", "SC090312")),
    ("LEI : 969500WESYQMQ1F2C272", ("lei", "", "969500WESYQMQ1F2C272")),
    ("Code ISIN : FR0000130403", ("isin", "", "FR0000130403")),
])
def test_a_number_is_read_as_its_register_writes_it(text, want):
    assert found(text) == [want]


@pytest.mark.parametrize("text", [
    "RCS Paris 380 129 867",                      # the check digit is wrong
    "TVA FR 88 380129866",                        # the VAT key is wrong
    "380 129 866 actions composant le capital",   # nothing announces a number
    "RCS Paris 000 000 000",
    "VAT line: call 0800 511 511",                # Belgian shape, wrong check
    "CHE-101.329.562",
    "LEI 969500WESYQMQ1F2C273",
    "LEI 12345678901234567890",                   # digits only
    "ISIN FR0000130404",
    "code ZZ0000130403",                          # no such country
    "registered office: 12 rue de Paris, tel. number 0145",
])
def test_what_only_looks_like_a_number_is_left(text):
    assert not found(text)


def test_a_number_is_counted_once_per_document_with_its_surest_cue():
    got = numbers.tally([(1, "TVA FR 89 380129866"), (3, "RCS Paris 380 129 866, 380 129 866 RCS")])
    assert got == [(numbers.Number("register", "FRA", "380129866", "rcs"), 3, 1)]


def pdf(*pages: str) -> bytes:
    """A PDF of one line of text per page."""
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    parts = ["1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj",
             f"2 0 obj<</Type/Pages/Kids[{kids}]/Count {len(pages)}>>endobj",
             "3 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj"]
    for i, line in enumerate(pages):
        stream = f"BT /F1 12 Tf 50 700 Td ({line}) Tj ET"
        parts += [f"{4 + 2 * i} 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources"
                  f"<</Font<</F1 3 0 R>>>>/Contents {5 + 2 * i} 0 R>>endobj",
                  f"{5 + 2 * i} 0 obj<</Length {len(stream)}>>stream\n{stream}\nendstream endobj"]
    body, offsets = "%PDF-1.4\n", []
    for part in parts:
        offsets.append(len(body))
        body += part + "\n"
    xref = "".join(f"{o:010d} 00000 n \n" for o in offsets)
    return (f"{body}xref\n0 {len(parts) + 1}\n0000000000 65535 f \n{xref}"
            f"trailer<</Size {len(parts) + 1}/Root 1 0 R>>\nstartxref\n{len(body)}\n%%EOF").encode()


FILLER = "Communique de presse. Resultats annuels du groupe, chiffre d affaires en hausse. " * 2
SIGNED = pdf(FILLER, "Societe anonyme - 380 129 866 RCS Paris")


def test_a_pdf_gives_its_numbers_and_where_they_are():
    got = reading.read_pdf(SIGNED)
    assert (got.status, got.pages) == ("read", 2)
    assert got.found == [(numbers.Number("register", "FRA", "380129866", "rcs"), 1, 2)]
    assert reading.read_pdf(pdf("")).status == "no_text"
    assert reading.read_pdf(b"not a pdf").status == "unreadable"


def test_a_long_document_is_read_at_both_ends(monkeypatch):
    monkeypatch.setattr(reading, "END_PAGES", 1)
    got = reading.read_pdf(pdf(FILLER, "RCS Paris 380 129 866", "LEI 969500WESYQMQ1F2C272"))
    assert [(n.kind, page) for n, _, page in got.found] == [("lei", 3)]


def _fragile(data: bytes) -> reading.Reading:
    if data == b"crash":
        os._exit(1)
    if data == b"hang":
        time.sleep(600)
    return reading.Reading("read", 1, 200)


def test_a_file_that_crashes_or_hangs_the_reader_costs_only_itself():
    with reading.Readers(2, read=_fragile, patience=4) as readers:
        got = [(f, r.status) for f, r in readers.read([("a", b""), ("b", b"crash"), ("c", b"")])]
        assert got == [("a", "read"), ("b", "stuck"), ("c", "read")]
        assert [r.status for _, r in readers.read([("d", b"hang")])] == ["stuck"]
        assert [r.status for _, r in readers.read([("e", b"")])] == ["read"]


def test_a_batch_is_bounded_in_bytes_and_files(monkeypatch):
    monkeypatch.setattr(reading, "BATCH_BYTES", 10)
    monkeypatch.setattr(reading, "BATCH_FILES", 2)
    files = [("a", 4), ("b", 5), ("c", 1), ("d", 50), ("e", None)]
    assert list(reading.batches(files)) == [["a", "b"], ["c"], ["d"], ["e"]]


class _Store:
    """The object store, in memory."""

    def __init__(self, kept):
        self.kept, self.asked = kept, []

    def get(self, path):
        self.asked.append(path)
        return self.kept.get(path)


@pytest.fixture
def conn():
    """A store with an empty ``infofin`` schema."""
    with psycopg.connect(DSN, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS infofin CASCADE")
        index.ensure_schema(connection)
        cache.ensure_schema(connection)
        reading.ensure_schema(connection)
        yield connection


def _numbers(conn) -> list[tuple]:
    return conn.execute("SELECT file, kind, value FROM infofin.doc_number ORDER BY 1, 2").fetchall()


@needs_db
def test_each_kept_pdf_is_read_once_per_reader(conn, monkeypatch):
    files = {"A/1.pdf": SIGNED, "A/2.PDF": pdf(FILLER, "LEI 969500WESYQMQ1F2C272"),
             "A/3.pdf": b"junk"}
    conn.cursor().executemany(
        "INSERT INTO infofin.file (file, status, bytes) VALUES (%s, %s, %s)",
        [*((f, 200, len(d)) for f, d in files.items()), ("A/4.pdf", 200, 5), ("A/5.pdf", 404, None),
         ("A/6.zip", 200, 5)])
    store = _Store(files)
    monkeypatch.setattr(cache.Cache, "from_env", classmethod(lambda cls: store))
    counts = job.step_numbers(conn, max_reads=100, readers=1)
    assert (counts["read"], counts["unreadable"], counts["not_in_store"]) == (2, 1, 1)
    assert _numbers(conn) == [("A/1.pdf", "register", "380129866"),
                              ("A/2.PDF", "lei", "969500WESYQMQ1F2C272")]
    store.asked.clear()
    job.step_numbers(conn, max_reads=100, readers=1)
    assert store.asked == ["A/4.pdf"]  # only the one the store did not give
    monkeypatch.setattr(reading, "READER", reading.READER + 1)
    store.kept["A/1.pdf"] = pdf(FILLER, "nothing")  # a newer reader reads all again
    assert job.step_numbers(conn, max_reads=100, readers=1)["read"] == 2
    assert _numbers(conn) == [("A/2.PDF", "lei", "969500WESYQMQ1F2C272")]


@needs_db
def test_one_reading_run_at_a_time_and_none_without_a_store(conn, monkeypatch):
    monkeypatch.setattr(cache.Cache, "from_env", classmethod(lambda cls: None))
    assert job.step_numbers(conn, max_reads=1, readers=1) == {"skipped_no_cache": 1}
    monkeypatch.setattr(cache.Cache, "from_env", classmethod(lambda cls: _Store({})))
    with psycopg.connect(DSN, autocommit=True) as other:
        other.execute("SELECT pg_advisory_lock(%s)", (job.NUMBERS_LOCK,))
        assert job.step_numbers(conn, max_reads=1, readers=1) == {"skipped_busy": 1}
