"""AMF threshold-crossing notices (src/amf, src/etl/load_amf_notices.py).

The parser runs on real notices (tests/fixtures/amf: the text of seven
notices from 2006 to 2026, and LVMH's 226C2162 as BDIF gives it: its index
record and its PDF). The store tests need a disposable Postgres in
AMF_PG_TEST_DSN (or ESEF_PG_TEST_DSN; skipped otherwise); they drop and
recreate the ``amf`` schema there::

    docker run -d --name amf-pg -e POSTGRES_PASSWORD=t -e POSTGRES_DB=t \\
        -p 127.0.0.1:55435:5432 postgres:16-alpine
    AMF_PG_TEST_DSN=postgresql://postgres:t@127.0.0.1:55435/t pytest tests/test_amf_notices.py
"""
from __future__ import annotations

# pylint: disable=redefined-outer-name

import html
import json
import os
import re
import time
from datetime import date
from pathlib import Path

import psycopg
import pytest
import requests

from src.amf import bdif, store
from src.amf import parse as amf_parse
from src.amf.parse import fr_date, number, parse
from src.amf.text import pdf_text
from src.api.routers.query import _SQL_FORBIDDEN, _validate
from src.data_quality.assertions.catalog import ASSERTIONS
from src.etl import load_amf_notices

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "amf"
ARTICLE = Path(__file__).resolve().parents[1] / "src" / "docs" / "articles" / "store-holdings.html"
DSN = os.environ.get("AMF_PG_TEST_DSN") or os.environ.get("ESEF_PG_TEST_DSN")
needs_db = pytest.mark.skipif(not DSN, reason="AMF_PG_TEST_DSN not set")


def notice(numero: str) -> amf_parse.Notice:
    """A fixture notice, parsed."""
    return parse((FIXTURES / f"{numero}.txt").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# The parser, on real notices
# ---------------------------------------------------------------------------

def test_lvmh_header_and_declarant():
    """226C2162: the header, and Agache without its footnote mark."""
    n = notice("226C2162")
    assert (n.numero, n.isin, n.isin_suffix, n.date) == ("226C2162", "FR0000121014", "FS1002",
                                                          "2026-11-26")
    assert (n.kind, n.issuer, n.market) == ("crossing", "LVMH MOET HENNESSY-LOUIS VUITTON",
                                            "Euronext Paris")
    assert (n.declarant, n.declarant_footnotes) == ("Agache", [1])
    assert n.declarant_form == "la société en commandite par actions"
    assert n.declarant_address == "41 avenue Montaigne, 75008 Paris"
    assert n.received == "2026-11-20"
    assert n.cause.startswith("Ce franchissement de seuils résulte de la fusion-absorption")
    assert n.status == "full"


def test_lvmh_crossing_holding_and_table():
    """The crossing, the family group's total, and its table row by row."""
    n = notice("226C2162")
    [c] = n.crossings
    assert (c.holder, c.direction, c.date, c.thresholds, c.applies_to, c.mode) == (
        "Agache", "up", "2026-11-20", [5.0], "both", "directement")
    assert (c.shares, c.votes, c.pct_capital, c.pct_votes) == (36009560, 68149199, 7.28, 9.17)
    assert [(h.shares, h.pct_capital, h.pct_votes) for h in n.holdings] == [
        (248935157, 50.33, 66.27)]
    rows = [(p.holder, p.footnotes, p.shares, p.pct_capital, p.votes, p.pct_votes, p.is_total)
            for p in n.positions]
    assert rows == [
        ("Famille Arnault", [3], 2825597, 0.57, 5338640, 0.72, False),
        ("Agache", [1], 36009560, 7.28, 68149199, 9.17, False),
        ("Christian Dior", [4], 210100000, 42.48, 419109750, 56.38, False),
        ("Total groupe familial Arnault", [], 248935157, 50.33, 492597589, 66.27, True)]


def test_lvmh_footnotes_and_base_capital():
    """The footnotes carry the control chain; one gives the base capital."""
    n = notice("226C2162")
    assert sorted(n.footnotes) == [1, 2, 3, 4, 5]
    assert "contrôlée par la société par actions simplifiée Agache Commandité" in n.footnotes[1]
    assert n.footnotes[4].startswith("Société anonyme contrôlée par Agache SCA")
    assert (n.base_shares, n.base_votes) == (494606080, 743358184)


def test_two_thresholds_and_an_intent():
    """206C2364: 5% and 10% at once, then a declaration of intent."""
    n = notice("206C2364")
    [c] = n.crossings
    assert (c.holder, c.direction, c.thresholds, c.applies_to) == (
        "Tikehau Capital Partners", "up", [5.0, 10.0], "both")
    assert (c.pct_capital, c.pct_votes) == (10.174, 10.17)
    assert n.intent


def test_a_sale_down_to_nothing():
    """210C1298: 'ne plus détenir … aucun titre' is a holding of zero."""
    [c] = notice("210C1298").crossings
    assert (c.direction, c.date, c.thresholds) == ("down", "2010-12-17", [5.0])
    assert (c.shares, c.pct_capital, c.pct_votes) == (0.0, 0.0, 0.0)


def test_a_declaration_of_intent_alone():
    """217C2968: an intent notice; its text is kept."""
    n = notice("217C2968")
    assert (n.kind, n.issuer, n.declarant) == ("intent", "YMAGIS", "Targetin")
    assert n.complement_of == ["217C2951"]
    assert "acquisition a été réalisée sur fonds propres" in n.intent


def test_a_pact_keeps_its_text():
    """215C2135: a shareholders' agreement; nothing to read as a figure."""
    n = notice("215C2135")
    assert (n.kind, n.issuer) == ("pact", "WENDEL")
    assert not n.crossings
    assert "engagement collectif de conservation" in n.body


def test_several_declarants_with_one_date():
    """223C2107: three declarants under one AMF preamble, dated once."""
    n = notice("223C2107")
    assert n.declarant == "M. Bernard Huvé"
    assert [(c.holder, c.direction, c.date) for c in n.crossings][:2] == [
        ("M. Bernard Huvé", "down", "2023-12-21"), ("M. Eric Matteucci", "down", "2023-12-21")]
    assert n.crossings[2].thresholds == [5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 33.33, 50.0]


def test_two_headings_and_two_thirds():
    """209C1554: a crossing and an exemption under two headings; '2/3'."""
    n = notice("209C1554")
    assert n.issuer == "TESSI"
    assert "Information consécutive à une dérogation" in n.title
    assert n.crossings[1].thresholds == [66.67]
    assert n.crossings[1].applies_to == "votes"


def test_footnotes_at_a_page_foot_without_a_rule():
    """209C1527: page 1's notes sit under the body with no rule above them."""
    n = notice("209C1527")
    assert sorted(n.footnotes) == list(range(1, 11))
    rows = [(p.holder, p.footnotes) for p in n.positions[:2]]
    assert rows == [("M. Serge Voltz", []), ("Salariés", [5])]
    assert ("BHC", [8]) in [(p.holder, p.footnotes) for p in n.positions]


def test_a_table_of_dated_situations():
    """213C1987: one holder's stake at successive dates, in combined columns
    (actions et droits de vote, % du capital et des droits de vote)."""
    dated = [p for p in notice("213C1987").positions if p.section_date]
    assert dated[0].section == "Situation au 20 décembre 2012"
    assert (dated[0].section_date, dated[0].shares, dated[0].pct_capital) == (
        "2012-12-20", 142015853, 37.05)
    assert all(p.shares == p.votes and p.pct_capital == p.pct_votes for p in dated)


def test_a_declarant_acting_for_others():
    """218C2048: the manager declares; on whose behalf is kept apart."""
    n = notice("218C2048")
    assert n.declarant == "BlackRock, Inc."
    assert n.declarant_capacity.startswith("agissant pour le compte de clients et de fonds")
    assert n.crossings[0].holder == "BlackRock, Inc."


def test_a_capitalised_form_is_part_of_the_name():
    """218C2056: "la Société Générale" is a name, not a form and "Générale"."""
    n = notice("218C2056")
    assert (n.declarant, n.declarant_form) == ("Société Générale", None)


def test_a_title_in_other_words():
    """226C2107: no "Déclaration…": the title is the line after the date,
    and the issuer the one after it."""
    text = ("      226C2107\n      FR0010481960-EX06\n" + " " * 60 + "19 novembre 2026\n\n"
            "      Examen de la mise en œuvre éventuelle d’une offre publique de retrait\n"
            "                    (article 236-6 du règlement général)\n\n"
            "                                  ARGAN\n\n"
            "                             (Euronext Paris)\n\n"
            "Par courrier reçu le 18 novembre 2026, la société X a informé l’AMF.\n")
    n = parse(text)
    assert n.title.startswith("Examen de la mise en œuvre")
    assert (n.issuer, n.market, n.isin) == ("ARGAN", "Euronext Paris", "FR0010481960")


def test_a_bullet_subject_ends_at_its_verb():
    """226C2260: "- EDF Holding3 a déclaré, avoir franchi …" is EDF Holding."""
    text = ("226C2260\nFR0000031023-FS1\n2 décembre 2026\n"
            "Déclaration de franchissement de seuils (article L. 233-7 du code de commerce)\n"
            "ELECTRICITE DE STRASBOURG\n(Euronext Paris)\n"
            "Par courrier reçu le 1er décembre 2026, l’Autorité des marchés financiers a été "
            "destinataire des déclarations suivantes :\n"
            "- la société EDF Holding3 a déclaré, avoir franchi individuellement en hausse, le 1er "
            "décembre 2026, les seuils de 50% du capital et des droits de vote de la société "
            "ELECTRICITE DE STRASBOURG et détenir 3 700 000 actions, soit 51,68% du capital et "
            "des droits de vote de cette société ;\n"
            "________\n1 Note.\n2 Note.\n3 Société anonyme détenue par EDF.\n")
    [c] = parse(text).crossings
    assert (c.holder, c.pct_capital) == ("EDF Holding", 51.68)


def test_a_place_in_the_form_is_not_the_name():
    """"la société de droit des Iles Caïmans JD.com, Inc." is JD.com, Inc."""
    from src.amf.parse import strip_form  # pylint: disable=import-outside-toplevel
    assert strip_form("la société de droit des Iles Caïmans JD.com, Inc.")[1] == "JD.com, Inc."
    assert strip_form("la société de droit suisse UBS Group AG")[1] == "UBS Group AG"


def test_a_heading_in_other_words_is_not_the_issuer():
    """A second heading worded as a sentence stays in the title."""
    text = ("226C2177\nFR0013451333-DER5\n3 novembre 2026\n"
            "Déclaration de franchissement de seuils\n"
            "Examen des conséquences d’une mise en concert et constat de non-lieu à l’obligation\n"
            "FDJ UNITED\n(Euronext Paris)\nPar courrier reçu le 1er novembre 2026, X a déclaré.\n")
    n = parse(text)
    assert n.issuer == "FDJ UNITED"
    assert "Examen des conséquences" in n.title


@pytest.mark.parametrize("numero", [p.stem for p in sorted(FIXTURES.glob("*.txt"))])
def test_every_percentage_read_is_in_the_notice(numero):
    """No figure is invented: each percentage read appears as written."""
    text = (FIXTURES / f"{numero}.txt").read_text(encoding="utf-8")
    flat = re.sub(r"\s+", " ", text)
    n = parse(text)
    for row in [*n.crossings, *n.holdings, *n.positions]:
        for value in (row.pct_capital, row.pct_votes):
            if value not in (None, 0.0):
                assert f"{value:.10g}".replace(".", ",") in flat, (numero, value)


def test_a_line_that_almost_matches_a_row_is_quick():
    """The table-row pattern once backtracked exponentially (minutes on a
    15 kB notice): a long run of figures ending in a letter must stay fast."""
    text = "226C0000\nFR0000121014-FS1\n1 janvier 2026\nDéclaration de franchissement\nX\n" + \
           "Holder   " + "1 234 " * 400 + "a\n"
    start = time.monotonic()
    parse(text)
    assert time.monotonic() - start < 1.0


def test_dates_and_numbers_as_the_notices_write_them():
    """French dates, spaced thousands, decimal commas."""
    assert fr_date("1er décembre 2026") == "2026-12-01"
    assert fr_date("31 juillet 2024") == "2024-07-31"
    assert fr_date("31 Smarch 2024") is None
    assert (number("210 100 000"), number("5,088"), number("1.234.567"), number("-")) == (
        210100000, 5.088, 1234567, None)


def test_the_pdf_reads_as_layout_text():
    """pypdf's layout mode keeps the table's columns (the parse depends on it)."""
    text, pages = pdf_text((FIXTURES / "226C2162.pdf").read_bytes())
    assert pages == 1
    assert parse(text).positions[2].holder == "Christian Dior"


# ---------------------------------------------------------------------------
# BDIF: paced, paged, retried; files kept once
# ---------------------------------------------------------------------------

class FakeResponse:  # pylint: disable=too-few-public-methods
    """A requests.Response stand-in."""

    def __init__(self, status: int = 200, payload: dict | None = None, content: bytes = b""):
        self.status_code = status
        self._payload = payload
        self.content = content

    def json(self):
        """The JSON body."""
        return self._payload

    def raise_for_status(self):
        """Raise on 4xx."""
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class FakeSession:  # pylint: disable=too-few-public-methods
    """Answers GETs from a list, recording them."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls: list[tuple[str, dict | None]] = []
        self.headers: dict = {}

    def get(self, url, params=None, timeout=None):  # pylint: disable=unused-argument
        """The next answer (an exception is raised)."""
        self.calls.append((url, params))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _client(answers, slept: list[float]) -> bdif.Bdif:
    return bdif.Bdif(session=FakeSession(answers), sleep=slept.append, pause=2.0)


def test_notices_are_read_page_by_page():
    """From/Size until total; the pause separates the requests."""
    pages = [FakeResponse(payload={"total": 3, "result": [{"numero": "a"}, {"numero": "b"}]}),
             FakeResponse(payload={"total": 3, "result": [{"numero": "c"}]})]
    slept: list[float] = []
    client = _client(pages, slept)
    got = [r["numero"] for r in client.notices(date(2026, 1, 1), date(2026, 12, 31))]
    assert got == ["a", "b", "c"]
    calls = client._session.calls  # pylint: disable=protected-access
    assert [c[1]["From"] for c in calls] == [0, 2]
    assert calls[0][1]["TypesInformation"] == "SPDE"
    assert calls[0][1]["DateDebut"] == "2026-01-01T00:00:00.000Z"
    assert slept
    assert all(s <= 2.0 for s in slept)


def test_a_window_at_the_cap_is_refused():
    """A query counts 10,000 at most: that window is too wide to trust."""
    client = _client([FakeResponse(payload={"total": 10_000, "result": []})], [])
    with pytest.raises(bdif.WindowTooWide):
        list(client.notices(date(2006, 1, 1), date(2026, 12, 31)))


def test_a_refusal_waits_and_retries():
    """A 503 or a timeout waits BACKOFF's next step, then asks again."""
    slept: list[float] = []
    client = _client([FakeResponse(503), requests.Timeout("slow"),
                      FakeResponse(content=b"%PDF")], slept)
    assert client.document("2026/226C2162/x.pdf") == b"%PDF"
    assert bdif.BACKOFF[0] in slept
    assert bdif.BACKOFF[1] in slept


def test_bdif_that_never_answers_fails_the_request():
    """After the last wait, the error goes up (the run fails, nothing half-kept)."""
    client = _client([FakeResponse(503)] * (len(bdif.BACKOFF) + 1), [])
    with pytest.raises(RuntimeError):
        client.document("x")


def _record() -> dict:
    return json.loads((FIXTURES / "226C2162.json").read_text(encoding="utf-8"))


def test_the_cache_keeps_records_and_documents_once(tmp_path):
    """A record is rewritten only when BDIF changed it; a document is kept once."""
    cache = bdif.Cache(tmp_path)
    record = _record()
    assert cache.save_record(record) is True
    assert cache.save_record(record) is False
    assert cache.save_record({**record, "version": 2}) is True
    [doc] = bdif.documents(record)
    assert not cache.has_document(record, doc)
    cache.save_document(record, doc, b"%PDF")
    assert cache.has_document(record, doc)
    assert cache.read_document(record, doc) == b"%PDF"
    assert cache.record_path(record) == tmp_path / "notices" / "2026" / "226C2162.json"
    assert [r["numero"] for r in cache.records([2026])] == ["226C2162"]


class FakeBdif:
    """A Bdif stand-in that serves one record and counts document fetches."""

    def __init__(self, records):
        self.records = records
        self.fetched: list[str] = []
        self.requests = 0

    def notices(self, start, end):  # pylint: disable=unused-argument
        """The records."""
        return iter(self.records)

    def document(self, path):
        """A fake PDF."""
        self.fetched.append(path)
        return b"%PDF"


def test_fetch_never_asks_twice_for_a_document(tmp_path):
    """The second run finds the document kept and asks BDIF for nothing."""
    cache = bdif.Cache(tmp_path)
    client = FakeBdif([_record()])
    window = [(date(2026, 1, 1), date(2026, 12, 31))]
    assert load_amf_notices.fetch(client, cache, window)["documents_fetched"] == 1
    assert load_amf_notices.fetch(client, cache, window)["documents_fetched"] == 0
    assert len(client.fetched) == 1


class MissingDocBdif(FakeBdif):
    """A Bdif stand-in whose .htm document is gone (404)."""

    def document(self, path):
        """404 for the .htm, a PDF otherwise."""
        if path.endswith(".htm"):
            response = requests.Response()
            response.status_code = 404
            raise requests.HTTPError("404", response=response)
        return super().document(path)


def test_a_document_bdif_no_longer_serves_is_skipped(tmp_path):
    """212C0884 lists an .htm (404) and a .pdf: the run keeps the PDF and
    goes on; the .htm is counted missing."""
    record = {**_record(), "numero": "212C0884", "indexYear": 2012, "documents": [
        {"nomFichier": "212C0884.htm", "path": "2012/212C0884/A.htm", "format": None,
         "accessible": True, "docRegulateur": True},
        {"nomFichier": "212C0884.pdf", "path": "2012/212C0884/B.pdf", "format": None,
         "accessible": True, "docRegulateur": True}]}
    out = load_amf_notices.fetch(MissingDocBdif([record]), bdif.Cache(tmp_path),
                                 [(date(2012, 1, 1), date(2012, 12, 31))])
    assert (out["documents_fetched"], out["documents_missing"]) == (1, 1)


def test_the_format_comes_from_the_name_when_bdif_leaves_it_empty():
    """An empty format reads from the file's extension."""
    assert bdif.doc_format({"format": None, "nomFichier": "212C0884.htm"}) == "HTM"
    assert bdif.doc_format({"format": "PDF", "nomFichier": "x"}) == "PDF"
    assert bdif.doc_format({"format": None, "path": "2012/212C0884/X.pdf"}) == "PDF"


def test_years_read_as_ranges_and_lists():
    """--years 2006-2008,2026."""
    assert load_amf_notices._years("2006-2008,2026") == [2006, 2007, 2008, 2026]  # pylint: disable=protected-access


# ---------------------------------------------------------------------------
# The article and the DQ assertions
# ---------------------------------------------------------------------------

def _article_queries() -> list[str]:
    text = ARTICLE.read_text(encoding="utf-8")
    return [html.unescape(q) for q in re.findall(r"<pre><code>(.*?)</code></pre>", text, re.S)]


def test_every_article_query_passes_the_studio_validator():
    """The article's examples are what the assistant copies."""
    queries = _article_queries()
    assert len(queries) >= 4
    for query in queries:
        _validate(query, _SQL_FORBIDDEN, "SQL")


def test_the_amf_assertions_are_guarded():
    """Each reads the amf schema only where it exists."""
    ids = {a.id for a in ASSERTIONS if "amf." in a.query}
    assert ids == {"stats.amf_crossings_read", "stats.amf_percentages_in_range",
                   "stats.amf_text_present", "stats.amf_years_complete"}
    for assertion in ASSERTIONS:
        if assertion.id in ids:
            assert "to_regclass('amf.notice') IS NULL" in assertion.query


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------

@pytest.fixture
def db():
    """A clean amf schema."""
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS amf CASCADE")
        yield conn


@pytest.fixture
def lvmh_cache(tmp_path) -> bdif.Cache:
    """A cache holding LVMH's 226C2162 as BDIF gave it."""
    cache = bdif.Cache(tmp_path)
    record = _record()
    cache.save_record(record)
    cache.save_document(record, bdif.documents(record)[0],
                        (FIXTURES / "226C2162.pdf").read_bytes())
    return cache


@needs_db
def test_the_assertions_read_zero_where_the_schema_is_absent(db):
    """An environment the loader has not run in passes."""
    for assertion in ASSERTIONS:
        if assertion.id.startswith("stats.amf_"):
            cur = db.execute(assertion.query)
            row = dict(zip([d.name for d in cur.description], cur.fetchone()))
            assert assertion.evaluate(row)[0], assertion.id


@needs_db
def test_a_notice_loads_whole_and_once(db, lvmh_cache):
    """Every table gets its rows; the next run finds the notice current."""
    records = list(lvmh_cache.records())
    assert load_amf_notices.load(DSN, lvmh_cache, records)["loaded"] == 1
    assert load_amf_notices.load(DSN, lvmh_cache, records)["current"] == 1
    row = db.execute("SELECT numero, version, isin, issuer, declarant, kind, parse_status, "
                     "date_publication IS NOT NULL, record->>'domaine', pages "
                     "FROM amf.notice").fetchone()
    assert row == ("226C2162", 1, "FR0000121014", "LVMH MOET HENNESSY-LOUIS VUITTON", "Agache",
                   "crossing", "full", True, "DOP", 1)
    counts = db.execute(
        "SELECT (SELECT count(*) FROM amf.crossing), (SELECT count(*) FROM amf.holding), "
        "(SELECT count(*) FROM amf.position), (SELECT count(*) FROM amf.footnote), "
        "(SELECT count(*) FROM amf.notice_company), (SELECT count(*) FROM amf.document)"
    ).fetchone()
    assert counts == (1, 1, 4, 5, 1, 1)


@needs_db
def test_a_new_parser_reads_the_notice_again(db, lvmh_cache, monkeypatch):  # pylint: disable=unused-argument
    """PARSER_VERSION moving reloads what is kept, without fetching."""
    records = list(lvmh_cache.records())
    load_amf_notices.load(DSN, lvmh_cache, records)
    monkeypatch.setattr(amf_parse, "PARSER_VERSION", amf_parse.PARSER_VERSION + 1)
    assert load_amf_notices.load(DSN, lvmh_cache, records)["loaded"] == 1


@needs_db
def test_the_article_queries_and_assertions_on_a_load(db, lvmh_cache):
    """Each example answers; the assertions hold on a real notice."""
    load_amf_notices.load(DSN, lvmh_cache, list(lvmh_cache.records()))
    results = [db.execute(q).fetchall() for q in _article_queries()]
    holders = results[0]
    assert [(h[2], float(h[3])) for h in holders] == [
        ("Famille Arnault", 0.57), ("Agache", 7.28), ("Christian Dior", 42.48)]
    assert all(results), "an example came back empty"
    for assertion in ASSERTIONS:
        if assertion.id.startswith("stats.amf_"):
            cur = db.execute(assertion.query)
            row = dict(zip([d.name for d in cur.description], cur.fetchone()))
            assert assertion.evaluate(row)[0], (assertion.id, row)


@needs_db
def test_main_loads_from_the_cache(db, lvmh_cache, monkeypatch):  # pylint: disable=unused-argument
    """--years --no-fetch reads only the cache and says what it holds."""
    monkeypatch.setenv("STATS_DATABASE_URL", DSN)
    assert load_amf_notices.main(["--cache-dir", str(lvmh_cache.root), "--years", "2026",
                                  "--no-fetch", "--no-graph"]) == 0
    assert load_amf_notices.LAST_SUMMARY.startswith("1 notices: 1 loaded, 0 current, 0 failed")
    assert store.counts(db)["full"] == 1
