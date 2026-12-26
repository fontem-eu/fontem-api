"""Every fact of every ESEF report into the stats store (load_esef_facts).

The loading tests need a disposable Postgres in ESEF_PG_TEST_DSN (skipped
otherwise); they drop and recreate the ``esef`` schema there::

    docker run -d --name esef-pg -e POSTGRES_PASSWORD=t -e POSTGRES_DB=t \\
        -p 127.0.0.1:55433:5432 postgres:16-alpine
    ESEF_PG_TEST_DSN=postgresql://postgres:t@127.0.0.1:55433/t pytest tests/test_esef_facts.py
"""
from __future__ import annotations

# pylint: disable=redefined-outer-name

import gzip
import html
import json
import os
import re
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from src.api.routers.query import _SQL_FORBIDDEN, _validate
from src.data_quality.assertions.catalog import ASSERTIONS
from src.esef_facts import store
from src.etl import load_esef_facts

DSN = os.environ.get("ESEF_PG_TEST_DSN")
needs_db = pytest.mark.skipif(not DSN, reason="ESEF_PG_TEST_DSN not set")

LVMH = "IOG4E947OATN0KJYSD45"
ARTICLE = Path(__file__).resolve().parents[1] / "src" / "docs" / "articles" / "store-filings.html"
YEAR = {"s": "2024-01-01", "e": "2024-12-31"}

# A cut of LVMH's 2024 report as esef-data-fetcher writes it (#25).
LVMH_FACTS = [
    {"c": "ifrs-full:DividendsPaid", "v": "556000000.0", "k": "n", "u": "iso4217:EUR", "d": -6,
     **YEAR, "x": {"ifrs-full:ComponentsOfEquityAxis": "ifrs-full:NoncontrollingInterestsMember"}},
    {"c": "ifrs-full:DividendsPaid", "v": "6492000000.0", "k": "n", "u": "iso4217:EUR", "d": -6,
     **YEAR, "x": {"ifrs-full:ComponentsOfEquityAxis":
                   "ifrs-full:EquityAttributableToOwnersOfParentMember"}},
    {"c": "ifrs-full:IncomeTaxesPaidRefundClassifiedAsOperatingActivities", "v": "5531000000.0",
     "k": "n", "u": "iso4217:EUR", "d": -6, **YEAR},
    {"c": "ifrs-full:ProfitLossBeforeTax", "v": "17781000000.0", "k": "n", "u": "iso4217:EUR",
     "d": -6, **YEAR},
    {"c": "ifrs-full:Equity", "v": "69287000000.0", "k": "n", "u": "iso4217:EUR", "d": -6,
     "e": "2024-12-31"},
    {"c": "ifrs-full:NameOfParentEntity", "v": "Christian Dior", "k": "t", **YEAR, "l": "fr"},
    {"c": "ifrs-full:NameOfUltimateParentOfGroup", "v": "Agache SCA", "k": "t", **YEAR, "l": "fr"},
    {"c": "ifrs-full:DisclosureOfRelatedPartyExplanatory", "v": "<p>Agache SCA</p>", "k": "b",
     **YEAR, "l": "fr"},
    {"c": "ifrs-full:DisclosureOfSignificantInvestmentsInSubsidiariesExplanatory",
     "v": "<table><tr><td>Sephora</td></tr></table>", "k": "b", **YEAR, "l": "fr"},
    {"c": "ifrs-full:Revenue", "v": None, "k": "n", "u": "iso4217:EUR", **YEAR},
]


def _url(lei: str = LVMH, end: str = "2024-12-31", country: str = "FR", seq: int = 0,
         name: str = "report") -> str:
    return f"https://filings.xbrl.org/{lei}/{end}/ESEF/{country}/{seq}/{name}.json"


def write_file(root: Path, facts: list[dict], *, lei: str = LVMH,  # pylint: disable=too-many-arguments
               end: str = "2024-12-31",
               country: str = "FR", seq: int = 0, name: str = "report",
               claimed: int | None = None, fmt: int = 1) -> Path:
    """A facts file as esef-data-fetcher writes it."""
    url = _url(lei, end, country, seq, name)
    path = root / lei / end / "ESEF" / country / str(seq) / f"{name}.jsonl.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    header = {"format": fmt, "url": url, "lei": lei, "period_end": end, "country": country,
              "currency": "EUR", "facts": len(facts) if claimed is None else claimed,
              "namespaces": {"ifrs-full": "https://xbrl.ifrs.org/taxonomy/2022-03-24/ifrs-full"},
              "taxonomy": ["http://lvmh.com/2024-12-31/x.xsd"]}
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for line in (header, *facts):
            fh.write(json.dumps(line) + "\n")
    return path


# ---------------------------------------------------------------------------
# Without a database
# ---------------------------------------------------------------------------

def test_a_number_becomes_a_typed_row():
    """value as reported, value_num parsed, dims as JSON, decimals an int."""
    row = store.fact_row(7, LVMH, LVMH_FACTS[0])
    assert row[:8] == (7, LVMH, "ifrs-full:DividendsPaid", "n", "556000000.0",
                       Decimal("556000000.0"), "iso4217:EUR", -6)
    assert row[8:10] == ("2024-01-01", "2024-12-31")
    assert json.loads(row[10]) == {
        "ifrs-full:ComponentsOfEquityAxis": "ifrs-full:NoncontrollingInterestsMember"}


def test_a_text_a_nil_number_and_an_exact_figure():
    """A text has no number; a nil fact keeps no value; INF decimals is NULL."""
    text = store.fact_row(1, LVMH, LVMH_FACTS[5])
    nil = store.fact_row(1, LVMH, LVMH_FACTS[-1])
    exact = store.fact_row(1, LVMH, {"c": "ifrs-full:NumberOfSharesIssued", "v": "500341700",
                                     "k": "n", "u": "xbrli:shares", "d": "INF", "e": "2024-12-31"})
    assert (text[4], text[5], text[11]) == ("Christian Dior", None, "fr")
    assert (nil[4], nil[5]) == (None, None)
    assert (exact[5], exact[7], exact[8]) == (Decimal("500341700"), None, None)


def test_a_filings_number_for_its_period_comes_from_its_url():
    """/0/ is the first filing for the period, /1/ the next."""
    raw = {"format": 1, "url": _url(seq=1), "lei": LVMH, "facts": 0}
    assert store._header(raw).seq == 1  # pylint: disable=protected-access


def test_a_slice_by_country_or_filer(tmp_path):
    """--country and --lei pick from the path, in a stable order."""
    write_file(tmp_path, LVMH_FACTS[:1])
    write_file(tmp_path, LVMH_FACTS[:1], lei="529900S21EQ1BO4ESM68", country="DE")
    every = list(load_esef_facts.facts_files(tmp_path))
    assert [p.relative_to(tmp_path).parts[0] for p in every] == ["529900S21EQ1BO4ESM68", LVMH]
    assert [p.parts[-6] for p in load_esef_facts.facts_files(tmp_path, ["fr"])] == [LVMH]
    assert not list(load_esef_facts.facts_files(tmp_path, leis=["nobody"]))


def test_a_report_from_dila_is_french_and_found_by_its_lei(tmp_path):
    """A report converted from DILA mirrors DILA's path: it is French, and
    its LEI is the header's."""
    dior = "969500WESYQMQ1F2C272"
    made = write_file(tmp_path, LVMH_FACTS[:1], lei=dior)
    path = tmp_path / "OPENDATA" / "AMF" / "MKW" / "2026" / "03" / "FCMKW133419.zip.jsonl.gz"
    path.parent.mkdir(parents=True)
    made.rename(path)
    assert list(load_esef_facts.facts_files(tmp_path, ["FR"])) == [path]
    assert not list(load_esef_facts.facts_files(tmp_path, ["DE"]))
    assert list(load_esef_facts.facts_files(tmp_path, leis=[dior.lower()])) == [path]
    assert not list(load_esef_facts.facts_files(tmp_path, leis=[LVMH]))


def test_no_facts_directory_fails_the_run(tmp_path, monkeypatch):
    """The fetcher not having written facts is a failure, not an empty success."""
    monkeypatch.setenv("STATS_DATABASE_URL", "postgresql://unused")
    assert load_esef_facts.main(["--facts-dir", str(tmp_path / "absent")]) == 1


def test_every_article_query_passes_the_studio_validator():
    """The article's examples are what the assistant copies."""
    queries = _article_queries()
    assert len(queries) >= 5
    for query in queries:
        _validate(query, _SQL_FORBIDDEN, "SQL")


def test_the_esef_assertions_read_zero_where_the_schema_is_absent():
    """An environment the loader has not run in reads 0, not an error."""
    ids = {a.id for a in ASSERTIONS if a.engine == "stats" and "esef." in a.query}
    assert ids == {"stats.esef_one_primary_report", "stats.esef_numbers_parse",
                   "stats.esef_french_reports_in_band", "stats.esef_currency_mistags_few"}
    for assertion in ASSERTIONS:
        if assertion.id in ids:
            assert assertion.query.startswith("SELECT CASE WHEN to_regclass('esef.report')")


def _article_queries() -> list[str]:
    text = ARTICLE.read_text(encoding="utf-8")
    return [html.unescape(q) for q in re.findall(r"<pre><code>(.*?)</code></pre>", text, re.S)]


# ---------------------------------------------------------------------------
# With a database
# ---------------------------------------------------------------------------

@pytest.fixture
def db():
    """A clean esef schema."""
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS esef CASCADE")
        store.ensure_schema(conn)
        yield conn


@needs_db
def test_a_report_loads_once(db, tmp_path):
    """Every fact lands; the next run finds the report current."""
    path = write_file(tmp_path, LVMH_FACTS)
    assert store.load_file(db, path) == "loaded"
    assert store.load_file(db, path) == "current"
    assert db.execute("SELECT count(*) FROM esef.fact").fetchone()[0] == len(LVMH_FACTS)
    report = db.execute("SELECT lei, country, seq, currency, namespaces->>'ifrs-full' "
                        "FROM esef.report").fetchone()
    assert report == (LVMH, "FR", 0, "EUR", "https://xbrl.ifrs.org/taxonomy/2022-03-24/ifrs-full")


@needs_db
def test_a_report_in_a_new_format_is_replaced_whole(db, tmp_path):
    """A reload deletes the old facts in the same transaction."""
    store.load_file(db, write_file(tmp_path, LVMH_FACTS))
    assert store.load_file(db, write_file(tmp_path, LVMH_FACTS[:3], fmt=2)) == "loaded"
    assert db.execute("SELECT count(*), max(format) FROM esef.fact JOIN esef.report "
                      "USING (report_id)").fetchone() == (3, 2)


@needs_db
def test_a_file_shorter_than_its_header_loads_nothing(db, tmp_path):
    """A truncated file is refused whole: no report, no facts."""
    path = write_file(tmp_path, LVMH_FACTS, claimed=len(LVMH_FACTS) + 5)
    with pytest.raises(ValueError):
        store.load_file(db, path)
    assert db.execute("SELECT count(*) FROM esef.report").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM esef.fact").fetchone()[0] == 0


@needs_db
def test_the_later_filing_of_a_period_is_primary(db, tmp_path):
    """Two filings for 2024: /1/ is read, /0/ kept; another year is its own."""
    for seq in (0, 1):
        store.load_file(db, write_file(tmp_path, LVMH_FACTS, seq=seq, name=f"r{seq}"))
    year_before = [{**f, "s": "2023-01-01", "e": "2023-12-31"} for f in LVMH_FACTS[:2]]
    store.load_file(db, write_file(tmp_path, year_before, end="2023-12-31"))
    assert store.mark_primary(db) == 2
    rows = db.execute("SELECT period_end::text, seq FROM esef.report WHERE is_primary "
                      "ORDER BY period_end").fetchall()
    assert rows == [("2023-12-31", 0), ("2024-12-31", 1)]
    assert store.mark_primary(db) == 0  # nothing changes a second time
    assert db.execute("SELECT count(*) FROM esef.primary_fact WHERE period_end = '2024-12-31' "
                      "AND concept = 'ifrs-full:DividendsPaid'").fetchone()[0] == 2


@needs_db
def test_each_figure_once_as_the_latest_report_gives_it(db, tmp_path):
    """The 2024 report restates 2023's tax paid and tags 2024's twice:
    latest_fact gives each year once, 2023 as restated, 2024's finer copy."""
    tax = "ifrs-full:IncomeTaxesPaidRefundClassifiedAsOperatingActivities"

    def paid(value: str, year: int, decimals: int = -6) -> dict:
        return {"c": tax, "v": value, "k": "n", "u": "iso4217:EUR", "d": decimals,
                "s": f"{year}-01-01", "e": f"{year}-12-31"}

    store.load_file(db, write_file(tmp_path, [paid("5000000000.0", 2023)], end="2023-12-31"))
    store.load_file(db, write_file(tmp_path, [paid("5531000000.0", 2024),
                                              paid("5531000000", 2024, decimals=-3),
                                              paid("5730000000.0", 2023)]))
    store.mark_primary(db)
    latest = db.execute("SELECT period_end::text, value FROM esef.latest_fact "
                        "WHERE concept = %s ORDER BY 1", (tax,)).fetchall()
    assert latest == [("2023-12-31", "5730000000.0"), ("2024-12-31", "5531000000")]
    assert db.execute("SELECT count(*) FROM esef.primary_fact WHERE concept = %s",
                      (tax,)).fetchone()[0] == 4


@needs_db
def test_the_article_queries_answer(db, tmp_path):
    """Each example runs and the dividends one gives LVMH's split."""
    store.load_file(db, write_file(tmp_path, LVMH_FACTS))
    store.mark_primary(db)
    queries = _article_queries()
    results = [db.execute(q).fetchall() for q in queries]
    assert all(results), [q.splitlines()[0] for q, r in zip(queries, results) if not r]
    dividends = next(r for q, r in zip(queries, results) if "DividendsPaid" in q)
    assert {(paid_to, amount) for _, paid_to, amount in dividends} == {
        ("ifrs-full:NoncontrollingInterestsMember", Decimal("556000000.0")),
        ("ifrs-full:EquityAttributableToOwnersOfParentMember", Decimal("6492000000.0"))}


@needs_db
def test_the_esef_assertions_hold_on_a_load(db, tmp_path):
    """The guarded queries read the real tables once they exist; a filer's
    broken tag (the source's error marker in place of a number) is no failure."""
    store.load_file(db, write_file(tmp_path, LVMH_FACTS))
    broken = {"c": "ifrs-full:Revenue", "v": "(ixTransformValueError)", "k": "n",
              "u": "iso4217:EUR", **YEAR}
    store.load_file(db, write_file(tmp_path, [broken], lei="529900S21EQ1BO4ESM68", country="DE"))
    store.mark_primary(db)
    for assertion in ASSERTIONS:
        if assertion.engine == "stats" and "esef." in assertion.query:
            cur = db.execute(assertion.query)
            row = dict(zip([d.name for d in cur.description], cur.fetchone()))
            held, observed = assertion.evaluate(row)
            if assertion.id == "stats.esef_french_reports_in_band":
                assert row["reports"] == 1  # one French report: below band, so it warns
            else:
                assert held, observed


@needs_db
def test_the_loader_runs_end_to_end(db, tmp_path, monkeypatch):  # pylint: disable=unused-argument
    """main(): loads, marks primaries, and says what it holds."""
    write_file(tmp_path, LVMH_FACTS)
    write_file(tmp_path, LVMH_FACTS[:2], lei="529900S21EQ1BO4ESM68", country="DE")
    monkeypatch.setenv("STATS_DATABASE_URL", DSN)
    assert load_esef_facts.main(["--facts-dir", str(tmp_path), "--country", "FR"]) == 0
    assert load_esef_facts.LAST_SUMMARY.startswith("1 files: 1 loaded, 0 already current, 0 failed")
