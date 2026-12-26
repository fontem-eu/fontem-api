"""INPI's filed annual accounts (src/inpi/accounts.py, src/etl/load_inpi_accounts.py).

The fixtures are real filings from INPI's stock of 2026-03-20
(tests/fixtures/inpi/filings.json): complete (C), simplified (S) and
consolidated (K) accounts, public and confidential. The store tests need a
disposable Postgres in INPI_PG_TEST_DSN (or AMF_PG_TEST_DSN /
ESEF_PG_TEST_DSN; skipped otherwise); they drop and recreate the ``inpi``
schema there::

    docker run -d --name inpi-pg -e POSTGRES_PASSWORD=t -e POSTGRES_DB=t \\
        -p 127.0.0.1:55437:5432 postgres:16-alpine
    INPI_PG_TEST_DSN=postgresql://postgres:t@127.0.0.1:55437/t pytest tests/test_inpi_accounts.py
"""
from __future__ import annotations

# pylint: disable=redefined-outer-name

import copy
import html
import json
import os
import zipfile
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg
import pytest

from src.api.routers.query import _SQL_FORBIDDEN, _validate
from src.catalogue import model as catalogue
from src.data_quality.assertions import catalog
from src.etl import load_inpi_accounts
from src.inpi import accounts

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "inpi" / "filings.json"
ARTICLE = Path(__file__).resolve().parents[1] / "src" / "docs" / "articles" / "store-accounts.html"
DSN = (os.environ.get("INPI_PG_TEST_DSN") or os.environ.get("AMF_PG_TEST_DSN")
       or os.environ.get("ESEF_PG_TEST_DSN"))
needs_db = pytest.mark.skipif(not DSN, reason="INPI_PG_TEST_DSN not set")
STOCK = "stock_RNE_comptes_annuels_NIVEAU1_20260320_1400.zip"
COL = {c: i for i, c in enumerate(accounts.COLUMNS)}


def filings() -> list[dict]:
    """The fixture filings, fresh copies."""
    return json.loads(FIXTURES.read_text(encoding="utf-8"))


def filing(type_bilan: str, conf: str = "0") -> dict:
    """The fixture filing of this type and confidentiality code."""
    for f in filings():
        ident = f["bilanSaisi"]["bilan"]["identite"]
        if f.get("typeBilan") == type_bilan and ident.get("codeConfidentialite") == conf:
            return f
    raise LookupError(f"no fixture {type_bilan}|{conf}")


def row(f: dict) -> dict:
    """account_row as a dict."""
    values = accounts.account_row(f, STOCK)
    assert values is not None
    return dict(zip(accounts.COLUMNS, values))


def obj(value):
    """A Jsonb's object."""
    return None if value is None else value.obj


# ---------------------------------------------------------------------------
# Reading values
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("000000032300000", 32_300_000), ("-00000001000000", -1_000_000), ("+000000000000012", 12),
    ("000000000000000", 0), ("", None), (None, None), ("  ", None), ("12,5", None),
    ("1E5", None), ("١٢", None), (True, None), (42, 42)])
def test_number_reads_inpi_amounts(raw, expected):
    assert accounts.number(raw) == expected


@pytest.mark.parametrize("raw, expected", [
    ("2018-12-31", "2018-12-31"), ("-0001-11-30", None), ("0000-00-00", None), ("", None),
    (None, None), ("2018-12-31T00:00:00", "2018-12-31"), ("1899-12-31", None)])
def test_dates_keep_only_real_days(raw, expected):
    assert accounts._date(raw) == expected  # pylint: disable=protected-access


def test_siren_is_nine_digits():
    assert accounts.siren("314685454") == "314685454"
    assert accounts.siren(" 314685454 ") == "314685454"
    for bad in ("31468545", "3146854540", "31468545X", "", None):
        assert accounts.siren(bad) is None


# ---------------------------------------------------------------------------
# Reading a filing
# ---------------------------------------------------------------------------

def test_items_keep_each_code_and_column():
    """Every line with an amount, columns in order, trailing empties left out."""
    f = filing("C")
    lines = [li for p in f["bilanSaisi"]["bilan"]["detail"]["pages"] for li in p["liasses"]]
    got = accounts.read_items(f)
    for li in lines:
        values = [accounts.number(li.get(m)) for m in accounts.COLUMNS_M]
        if any(v is not None for v in values):
            while values[-1] is None:
                values.pop()
            assert got.items[li["code"]] == values, li["code"]
        else:
            assert li["code"] not in got.items
    pages = f["bilanSaisi"]["bilan"]["detail"]["pages"]
    assert got.pages == sorted({int(p["numero"]) for p in pages})
    assert not got.odd


def test_a_complete_account_reads_into_columns():
    f = filing("C")
    r = row(f)
    ident = f["bilanSaisi"]["bilan"]["identite"]
    assert r["account_id"] == f["id"]
    assert r["siren"] == f["siren"]
    assert r["date_cloture"] == f["dateCloture"]
    assert r["type_bilan"] == "C"
    assert r["code_type_bilan"] == "C"
    assert r["code_confidentialite"] == 0
    assert r["code_greffe"] == ident["codeGreffe"]
    assert r["code_activite"] == ident["codeActivite"]
    assert r["duree_exercice_n"] == int(ident["dureeExerciceN"])
    assert r["code_devise"] == ident["codeDevise"]
    assert r["stock_file"] == STOCK
    assert r["deleted"] is False
    assert r["updated_at"].startswith(f["updatedAt"][:19])
    assert obj(r["items"]) == accounts.read_items(f).items


def test_each_account_type_reads():
    for type_bilan in ("C", "S", "K"):
        r = row(filing(type_bilan))
        assert r["type_bilan"] == type_bilan, type_bilan
        assert obj(r["items"]), type_bilan


def test_a_partly_confidential_filing_has_no_income_statement():
    """codeConfidentialite 2 ("Partiellement confidentiel"): the balance
    sheet without the income statement (C pages 03-04, S page 02)."""
    for type_bilan, withheld in (("C", {3, 4}), ("S", {2})):
        f = filing(type_bilan, "2")
        r = row(f)
        assert r["code_confidentialite"] == 2
        assert r["confidentiality"] == "Partiellement confidentiel"
        assert r["siren"] == f["siren"]
        assert r["date_cloture"]
        assert 1 in r["pages"]
        assert not withheld & set(r["pages"])
    assert row(filing("C", "2"))["num_depot"] == "B2017/004159"  # an older numbering


def test_fields_without_a_column_are_kept_in_extra():
    f = filing("C")
    f["newField"] = "x"
    f["bilanSaisi"]["bilan"]["identite"]["autre"] = 1
    extra = obj(row(f)["extra"])
    assert extra["newField"] == "x"
    assert extra["identite.autre"] == 1


def test_values_that_are_not_amounts_are_kept_aside():
    f = filing("C")
    f["bilanSaisi"]["bilan"]["detail"]["pages"][0]["liasses"][0]["m1"] = "12,50"
    r = row(f)
    code = f["bilanSaisi"]["bilan"]["detail"]["pages"][0]["liasses"][0]["code"]
    assert obj(r["odd_values"]) == {code: ["12,50"]}


def test_a_filing_without_siren_or_closing_is_not_read():
    for change in ({"siren": ""}, {"siren": "12345"}, {"id": None}):
        f = filing("C")
        f.update(change)
        assert accounts.account_row(f, STOCK) is None
    f = filing("C")
    f["dateCloture"] = ""
    f["bilanSaisi"]["bilan"]["identite"]["dateClotureExercice"] = "-0001-11-30"
    assert accounts.account_row(f, STOCK) is None


def test_the_tally_counts_types_and_codes():
    outcome = accounts.Counter()
    for f in filings():
        accounts.tally(accounts.account_row(f, STOCK), outcome)
    assert sum(v for k, v in outcome.items() if k.startswith("type_")) == len(filings())
    assert (outcome["type_C"], outcome["type_S"], outcome["type_K"]) == (2, 2, 1)
    assert (outcome["confidentiality_0"], outcome["confidentiality_2"]) == (3, 2)
    assert outcome["deleted"] == 0
    assert outcome["odd_values"] == 0


# ---------------------------------------------------------------------------
# Reading the stock
# ---------------------------------------------------------------------------

def _entry(items: list[dict]) -> str:
    return json.dumps(items, separators=(",", ":"))


def test_a_whole_entry_decodes_as_is():
    got, recovered = accounts.decode_entry(_entry(filings()))
    assert got == filings()
    assert not recovered


def test_an_entry_without_its_closing_bracket_is_recovered():
    """40 entries of the 2026-03-20 stock end '...},' (stock_000050...)."""
    text = _entry(filings())[:-1] + ","
    got, recovered = accounts.decode_entry(text)
    assert got == filings()
    assert recovered


def test_a_filing_cut_short_at_the_end_is_dropped():
    whole = _entry(filings())
    cut = whole[:whole.rindex('{"updatedAt"') + 40]
    got, recovered = accounts.decode_entry(cut)
    assert recovered
    assert got == filings()[:len(got)]
    assert len(got) == len(filings()) - 1


def _stock(tmp_path: Path, entries: dict[str, str]) -> Path:
    path = tmp_path / STOCK
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in entries.items():
            archive.writestr(name, text)
    return path


def test_entries_come_in_name_order_and_can_be_cut(tmp_path: Path):
    fs = filings()
    path = _stock(tmp_path, {"stock_000002.json": _entry(fs[2:])[:-1] + ",",
                             "stock_000001.json": _entry(fs[:2]), "readme.txt": "x"})
    got = list(accounts.entries(path))
    assert [(e.name, len(e.filings), e.recovered) for e in got] == [
        ("stock_000001.json", 2, False), ("stock_000002.json", len(fs) - 2, True)]
    assert [e.name for e in accounts.entries(path, first=1)] == ["stock_000001.json"]


# ---------------------------------------------------------------------------
# The dictionary and the key figures
# ---------------------------------------------------------------------------

#: Code, column the view reads, per account type (src/inpi/accounts.py inpi.key_figures).
KEY_FIGURES = {
    "C": [("DA", 1), ("DL", 1), ("CO", 3), ("EE", 1), ("CS", 3), ("CU", 3), ("FJ", 3),
          ("GW", 3), ("HK", 1), ("HN", 1), ("GJ", 3), ("GP", 3)],
    "K": [("DA", 1), ("DL", 1), ("CO", 3), ("EE", 1), ("CS", 3), ("FJ", 3), ("GW", 3),
          ("HK", 1), ("R6", 1), ("R8", 1), ("P2", 1), ("GJ", 3), ("GP", 3)],
    "S": [("120", 3), ("142", 3), ("110", 3), ("180", 3), ("210", 1), ("214", 1), ("218", 1),
          ("270", 1), ("280", 1), ("294", 1), ("306", 1), ("310", 1), ("136", 3)],
}


def test_the_dictionary_holds_each_account_type():
    types = accounts.codes()["types"]
    assert {t: len(v["codes"]) for t, v in types.items()} == {
        "A": 9, "AC": 41, "B": 15, "C": 239, "K": 149, "S": 117}
    assert types["C"]["codes"]["DL"]["label"] == "TOTAL (I)"
    assert types["S"]["codes"]["310"]["label"] == "Bénéfice ou perte"


def test_the_key_figures_read_columns_the_codes_have():
    types = accounts.codes()["types"]
    for type_bilan, pairs in KEY_FIGURES.items():
        for code, col in pairs:
            entry = types[type_bilan]["codes"][code]
            assert col in entry["columns"], (type_bilan, code, col)
            assert f"inpi.item(a.items, '{code}', {col})" in accounts.SCHEMA_SQL, code


def test_the_bad_keys_check_reads_the_partial_index():
    """The DQ query's predicate must be the index's for Postgres to use it."""
    assert catalog._INPI_BAD_KEYS == accounts.BAD_KEYS  # pylint: disable=protected-access
    assert f"WHERE {accounts.BAD_KEYS};" in accounts.SCHEMA_SQL


# ---------------------------------------------------------------------------
# The DQ assertions, the catalogue, the CronJob's cadence, the article
# ---------------------------------------------------------------------------

INPI_ASSERTIONS = {"stats.inpi_accounts_keys", "stats.inpi_accounts_public_share",
                   "stats.inpi_balance_sheets_balance", "stats.inpi_accounts_recent"}


def test_the_inpi_assertions_are_guarded():
    ids = {a.id for a in catalog.ASSERTIONS if "inpi." in a.query}
    assert ids == INPI_ASSERTIONS
    for assertion in catalog.ASSERTIONS:
        if assertion.id in ids:
            assert "to_regclass('inpi.account') IS NULL" in assertion.query
            assert assertion.evaluate({})[0], assertion.id  # not loaded here: passes


def test_the_newest_year_check():
    ev = catalog.by_id()["stats.inpi_accounts_recent"].evaluate
    this = catalog.date.today().year
    assert ev({"newest_year": this - 1})[0]
    assert ev({"newest_year": this - 2})[0]
    ok, observed = ev({"newest_year": this - 3})
    assert not ok
    assert "3 years back" in observed
    assert ev({"newest_year": 0}) == (True, "newest closing year held: not loaded in this "
                                            "environment")


def test_the_job_has_a_monthly_cadence():
    assert catalog.SOURCE_CADENCE_HOURS["etl-inpi-accounts"] == 912
    assert "('etl-inpi-accounts', 912)" in catalog._cadence_freshness_query()  # pylint: disable=protected-access


def test_the_catalogue_entry_points_at_the_loader():
    built = catalogue.build(catalogue.read())
    source = built.by_id["fr-annual-accounts"]
    assert source["producer"] == "load_inpi_accounts"
    assert source["status"] == "planned"
    assert source["cronjobs"] == ["etl-inpi-accounts"]
    assert (source["country"], source["category"]) == ("FRA", "annual_accounts")
    assert source["licence"] == "Licence Ouverte 2.0"


def _article_queries() -> list[str]:
    blocks = ARTICLE.read_text(encoding="utf-8").split("<pre><code>")[1:]
    return [html.unescape(b.split("</code></pre>", 1)[0]) for b in blocks]


def test_every_article_query_passes_the_studio_validator():
    queries = _article_queries()
    assert len(queries) >= 4
    for query in queries:
        _validate(query, _SQL_FORBIDDEN, "SQL")


def test_the_cli_reads_its_slices():
    args = load_inpi_accounts._parser().parse_args(  # pylint: disable=protected-access
        ["--siren", "314685454, 775670417", "--entries", "3", "--limit", "10", "--no-fetch"])
    assert args.siren == frozenset({"314685454", "775670417"})
    assert (args.entries, args.limit, args.fetch, args.no_fetch) == (3, 10, False, True)
    parser = load_inpi_accounts._parser()  # pylint: disable=protected-access
    with pytest.raises(SystemExit):
        parser.parse_args(["--fetch", "--no-fetch"])


def test_the_busy_hours_stop_a_fetch_run(monkeypatch):
    def busy(*_a, **_k):
        raise accounts_ftp.BusyHours("left alone")
    accounts_ftp = load_inpi_accounts.ftp
    monkeypatch.setattr(load_inpi_accounts, "_fetch", busy)
    assert load_inpi_accounts.main(["--fetch"]) == 2
    assert load_inpi_accounts.LAST_SUMMARY == "left alone"


# ---------------------------------------------------------------------------
# The load, on a stand-in connection (CI has no Postgres; the store tests
# below run the same against a real one)
# ---------------------------------------------------------------------------

class _Result:  # pylint: disable=too-few-public-methods
    def __init__(self, row=None) -> None:
        self.row = row

    def fetchone(self):
        return self.row


class FakeConn:
    """The statements accounts.py sends, answered from memory: the staged
    rows, the held filings (id -> updated_at) and the stock files."""

    def __init__(self) -> None:
        self.staged: list[tuple] = []
        self.held: dict[str, tuple] = {}
        self.stocks: dict[str, tuple] = {}
        self.statements: list[str] = []

    @contextmanager
    def transaction(self):
        yield
        self.staged = []  # ON COMMIT DELETE ROWS

    def cursor(self):
        return self

    @contextmanager
    def copy(self, statement: str):
        self.statements.append(statement)
        yield self

    def write_row(self, values: tuple) -> None:
        self.staged.append(values)

    def _latest(self) -> dict[str, tuple]:
        latest: dict[str, tuple] = {}
        for values in sorted(self.staged, key=lambda v: v[COL["updated_at"]] or ""):
            latest[values[0]] = values
        return latest

    def execute(self, statement: str, params=None) -> _Result:
        self.statements.append(statement)
        upd = COL["updated_at"]
        if statement.startswith("SELECT count(*) FILTER"):
            latest = self._latest()
            new = sum(1 for k in latest if k not in self.held)
            changed = sum(1 for k, v in latest.items()
                          if k in self.held and self.held[k][upd] != v[upd])
            return _Result((new, changed, len(latest)))
        if statement.startswith("INSERT INTO inpi.account"):
            for key, values in self._latest().items():
                if key not in self.held or self.held[key][upd] != values[upd]:
                    self.held[key] = values
        elif statement.startswith("SELECT finished_at FROM inpi.stock"):
            stock = self.stocks.get(params[0])
            return _Result((stock[-1],) if stock else None)
        elif statement.startswith("INSERT INTO inpi.stock"):
            self.stocks[params[0]] = (*params, "now")
        elif statement.startswith("SELECT count(*), max(date_cloture)"):
            closings = [v[COL["date_cloture"]] for v in self.held.values()]
            newest = max(closings) if closings else None
            return _Result((len(self.held), date.fromisoformat(newest) if newest else None))
        return _Result()


def test_load_stock_counts_new_changed_and_unchanged(tmp_path: Path):
    fs = filings()
    path = _stock(tmp_path, {"stock_000001.json": _entry(fs[:3]),
                             "stock_000002.json": _entry(fs[3:])[:-1] + ","})
    conn = FakeConn()
    first = accounts.load_stock(conn, path, batch=2)
    assert (first["entries"], first["entries_recovered"], first["filings"]) == (2, 1, len(fs))
    assert (first["new"], first["changed"], first["unchanged"]) == (len(fs), 0, 0)
    assert accounts.held(conn) == {"filings": len(fs), "newest_closing": "2023-12-31"}
    again = accounts.load_stock(conn, path)
    assert (again["new"], again["unchanged"]) == (0, len(fs))
    assert not accounts.stock_loaded(conn, STOCK)
    accounts.record_stock(conn, path, {"bytes": 1, "sha256": "ab"}, again,
                          datetime.now(timezone.utc))
    assert accounts.stock_loaded(conn, STOCK)


def test_load_stock_takes_slices(tmp_path: Path):
    fs = filings()
    broken = copy.deepcopy(fs[0])
    broken["id"], broken["siren"] = "no-siren", "12"
    path = _stock(tmp_path, {"stock_000001.json": _entry([broken, *fs[:2]]),
                             "stock_000002.json": _entry(fs[2:])})
    first_entry = accounts.load_stock(FakeConn(), path, accounts.Slice(entries=1))
    assert (first_entry["entries"], first_entry["filings"], first_entry["unreadable"]) == (1, 2, 1)
    one = accounts.load_stock(FakeConn(), path, accounts.Slice(sirens=frozenset({fs[3]["siren"]})))
    assert (one["filings"], one["new"]) == (1, 1)
    capped = accounts.load_stock(FakeConn(), path, accounts.Slice(limit=3))
    assert (capped["filings"], capped["entries"]) == (3, 2)
    assert not accounts.Slice(limit=3).whole
    assert accounts.Slice().whole


def test_ensure_schema_sends_the_schema():
    conn = FakeConn()
    accounts.ensure_schema(conn)
    assert conn.statements == [accounts.SCHEMA_SQL]


def test_the_loader_on_a_stand_in(tmp_path: Path, monkeypatch):
    fs = filings()
    _stock(tmp_path, {"stock_000001.json": _entry(fs)})
    conn = FakeConn()

    @contextmanager
    def connect(dsn, autocommit=False):
        assert dsn.startswith("postgresql://")
        assert autocommit
        yield conn
    monkeypatch.setattr(load_inpi_accounts.psycopg, "connect", connect)
    monkeypatch.setenv("STATS_DATABASE_URL", "postgresql+asyncpg://u@h/db")
    args = ["--cache-dir", str(tmp_path)]
    assert load_inpi_accounts.main(args) == 0
    assert load_inpi_accounts.LAST_SUMMARY.startswith(
        f"{STOCK}: 1 entries (0 recovered), {len(fs)} filings: {len(fs)} new, 0 changed")
    assert f"held {len(fs)} filings, newest closing 2023-12-31" in load_inpi_accounts.LAST_SUMMARY
    assert load_inpi_accounts.main(args) == 0
    assert "loaded whole already" in load_inpi_accounts.LAST_SUMMARY
    monkeypatch.setattr(load_inpi_accounts, "_fetch", lambda *_a: accounts.Counter(cached=1))
    assert load_inpi_accounts.main([*args, "--fetch-only"]) == 0
    assert load_inpi_accounts.LAST_SUMMARY == "fetched: {'cached': 1}"
    assert load_inpi_accounts.main([*args, "--fetch", "--reload"]) == 0
    assert "1 kept already" in load_inpi_accounts.LAST_SUMMARY


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------

@pytest.fixture
def conn():
    """A fresh inpi schema."""
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS inpi CASCADE")
        accounts.ensure_schema(c)
        accounts.ensure_schema(c)  # idempotent
        yield c


def _rows(fs: list[dict]) -> list[tuple]:
    return [accounts.account_row(f, STOCK) for f in fs]


@needs_db
def test_an_unchanged_filing_is_not_written_again(conn):
    fs = filings()
    first = accounts.upsert(conn, _rows(fs))
    assert (first["new"], first["changed"], first["unchanged"]) == (len(fs), 0, 0)
    loaded = dict(conn.execute("SELECT account_id, loaded_at FROM inpi.account").fetchall())
    again = accounts.upsert(conn, _rows(fs))
    assert (again["new"], again["changed"], again["unchanged"]) == (0, 0, len(fs))
    assert dict(conn.execute("SELECT account_id, loaded_at FROM inpi.account").fetchall()) == loaded
    changed = copy.deepcopy(fs)
    changed[0]["updatedAt"] = "2026-05-01T09:00:00+02:00"
    changed[0]["denomination"] = "RENAMED"
    third = accounts.upsert(conn, _rows(changed))
    assert (third["new"], third["changed"], third["unchanged"]) == (0, 1, len(fs) - 1)
    assert conn.execute("SELECT denomination FROM inpi.account WHERE account_id = %s",
                        (fs[0]["id"],)).fetchone()[0] == "RENAMED"


@needs_db
def test_an_id_twice_in_one_batch_keeps_the_newest(conn):
    f = filing("C")
    newer = copy.deepcopy(f)
    newer["updatedAt"] = "2026-06-01T00:00:00+02:00"
    newer["denomination"] = "NEWER"
    got = accounts.upsert(conn, _rows([f, newer]))
    assert (got["new"], got["duplicates"]) == (1, 1)
    assert conn.execute("SELECT denomination FROM inpi.account").fetchone()[0] == "NEWER"


def _expected(f: dict) -> dict:
    """The key figures computed in Python from the fixture's items."""
    items = accounts.read_items(f).items

    def item(code, col):
        values = items.get(code) or []
        return values[col - 1] if len(values) >= col else None
    if f["typeBilan"] == "S":
        sales = [item(c, 1) for c in ("210", "214", "218")]
        return {"capital": item("120", 3), "equity": item("142", 3),
                "total_assets": item("110", 3), "total_liabilities": item("180", 3),
                "revenue": sum(s or 0 for s in sales) if any(s is not None for s in sales)
                else None,
                "corporate_tax": item("306", 1), "financial_income": item("280", 1)}
    return {"capital": item("DA", 1), "equity": item("DL", 1), "total_assets": item("CO", 3),
            "total_liabilities": item("EE", 1), "revenue": item("FJ", 3),
            "corporate_tax": item("HK", 1), "financial_income": item("GP", 3)}


@needs_db
def test_the_key_figures_read_the_right_columns(conn):
    accounts.upsert(conn, _rows(filings()))
    for type_bilan in ("C", "S", "K"):
        f = filing(type_bilan)
        expected = _expected(f)
        cols = ", ".join(expected)
        got = conn.execute(f"SELECT {cols} FROM inpi.key_figures WHERE account_id = %s",
                           (f["id"],)).fetchone()
        assert dict(zip(expected, (None if v is None else int(v) for v in got))) == expected


@needs_db
def test_the_inpi_assertions_run_on_the_store(conn):
    accounts.upsert(conn, _rows(filings()))
    for assertion in catalog.ASSERTIONS:
        if assertion.id in INPI_ASSERTIONS:
            values = conn.execute(assertion.query).fetchone()
            assert values is not None, assertion.id
    keys = catalog.by_id()["stats.inpi_accounts_keys"]
    assert conn.execute(keys.query).fetchone()[0] == 0
    recent = catalog.by_id()["stats.inpi_accounts_recent"]
    assert conn.execute(recent.query).fetchone()[0] >= 2017


@needs_db
def test_every_article_query_runs(conn):
    accounts.upsert(conn, _rows(filings()))
    for query in _article_queries():
        conn.execute(query).fetchall()


@needs_db
def test_the_loader_reads_a_stock_once(tmp_path: Path, monkeypatch, conn):
    fs = filings()
    _stock(tmp_path, {"stock_000001.json": _entry(fs[:2]),
                      "stock_000002.json": _entry(fs[2:])[:-1] + ","})
    monkeypatch.setenv("STATS_DATABASE_URL", DSN)
    args = ["--cache-dir", str(tmp_path)]
    assert load_inpi_accounts.main(args) == 0
    summary = load_inpi_accounts.LAST_SUMMARY
    assert f"{STOCK}: 2 entries (1 recovered), {len(fs)} filings: {len(fs)} new" in summary
    assert "confidentiality {0: " in summary
    assert "types {C: " in summary
    assert load_inpi_accounts.main(args) == 0
    assert "loaded whole already" in load_inpi_accounts.LAST_SUMMARY
    assert load_inpi_accounts.main([*args, "--reload"]) == 0
    assert f"0 new, 0 changed, {len(fs)} unchanged" in load_inpi_accounts.LAST_SUMMARY
    one = fs[0]["siren"]
    conn.execute("TRUNCATE inpi.account")
    assert load_inpi_accounts.main([*args, "--siren", one]) == 0
    held = conn.execute("SELECT DISTINCT siren FROM inpi.account").fetchall()
    assert held == [(one,)]
    stock = conn.execute("SELECT entries, filings FROM inpi.stock").fetchall()
    assert stock == [(2, len(fs))]  # a slice does not mark the stock


def test_the_loader_needs_a_stock(tmp_path: Path):
    assert load_inpi_accounts.main(["--cache-dir", str(tmp_path)]) == 1
    assert "no stock kept" in load_inpi_accounts.LAST_SUMMARY
