"""TED's notices kept whole (src/ted_notices, src/etl/load_ted_notices.py).

The fixtures are real notices of 2012 to 2026 from TED's monthly packages.
The store tests need a disposable Postgres in TED_PG_TEST_DSN (or
AMF_PG_TEST_DSN / INPI_PG_TEST_DSN / ESEF_PG_TEST_DSN; skipped otherwise);
they drop and recreate the ``ted`` schema there::

    docker run -d --name ted-pg -e POSTGRES_PASSWORD=t -e POSTGRES_DB=t \\
        -p 127.0.0.1:55439:5432 postgres:16-alpine
    TED_PG_TEST_DSN=postgresql://postgres:t@127.0.0.1:55439/t pytest tests/test_ted_notices.py
"""
from __future__ import annotations

# pylint: disable=redefined-outer-name

import gzip
import io
import json
import os
import tarfile
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import psycopg
import pytest

from src.data.ted_raw_store import TedRawStore
from src.etl import gmr_id, load_ted_notices
from src.ted_notices import rows as ted_rows
from src.ted_notices import store

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ted_notices"
DSN = next((os.environ[name] for name in ("TED_PG_TEST_DSN", "AMF_PG_TEST_DSN",
                                          "INPI_PG_TEST_DSN", "ESEF_PG_TEST_DSN")
            if os.environ.get(name)), None)
needs_db = pytest.mark.skipif(not DSN, reason="TED_PG_TEST_DSN not set")
ALL = sorted(p.stem for p in FIXTURES.glob("*.xml"))


def xml(name: str) -> bytes:
    """A fixture's bytes."""
    return (FIXTURES / f"{name}.xml").read_bytes()


def notice(name: str) -> dict:
    """A fixture's notice row, by column."""
    return dict(zip(ted_rows.NOTICE_COLUMNS, ted_rows.read(xml(name)).notice))


def parties(name: str) -> list[dict]:
    """A fixture's organisations, by column."""
    return [dict(zip(ted_rows.PARTY_COLUMNS, p)) for p in ted_rows.read(xml(name)).parties]


@pytest.mark.parametrize("name, stage, kind", [
    ("legacy_2012", "award", "7"), ("legacy_2016_mod", "modification", "K"),
    ("legacy_2021", "award", "7"), ("eforms_2024_mod", "modification", "can-modif")])
def test_a_notices_place_in_a_procurement(name, stage, kind):
    row = notice(name)
    assert (row["stage"], row["type"]) == (stage, kind)
    assert row["form"]
    assert row["country"]
    assert (row["published"].startswith(("2012", "2016", "2021",
                                                                          "2024")))


@pytest.mark.parametrize("name", ALL)
def test_every_notice_has_a_title_a_buyer_and_its_supplier_a_town(name):
    """The forms of 2012 too, whose title the contract loader never read."""
    assert notice(name)["title"]
    held = parties(name)
    assert sum("buyer" in p["roles"] for p in held) >= 1
    suppliers = [p for p in held if "winner" in p["roles"]]
    assert suppliers
    assert all(p["town"] for p in suppliers)


def test_a_supplier_is_keyed_as_the_graph_keys_it():
    """The contract loader names a company without a number by its country
    as the notice writes it (ted_matcher), two letters before eForms."""
    supplier = next(p for p in parties("legacy_2012") if "winner" in p["roles"])
    assert supplier["name_clean"] == ted_rows.clean_name(supplier["name"])
    two_letters = {"DEU": "DE", "FRA": "FR", "POL": "PL", "ESP": "ES"}.get(
        supplier["country"], supplier["country"][:2])
    assert supplier["name_record_id"] == gmr_id.from_name(two_letters, supplier["name"])


@pytest.mark.parametrize("name, cleaned", [
    ("Sähkö-Äijät Oy", "saehkoeaeijaetoy"), ("Mészáros és Mészáros Zrt.", "meszarosesmeszaroszrt"),
    ("Łódź Sp. z o.o.", "łodzspzoo"), ("  ", None), (None, None)])
def test_names_are_cleaned_as_the_graph_cleans_them(name, cleaned):
    assert ted_rows.clean_name(name) == cleaned


@pytest.mark.parametrize("said, plain", [
    ("2019/S 200-484950", "484950-2019"), ("2023/S  017-047807 ", "47807-2023"),
    ("00047807-2023", "47807-2023"),
    ("047807-2023", "47807-2023"),
    ("1d8cdcd0-ae3a-4cd9-8726-eed5622dd966-01", "1d8cdcd0-ae3a-4cd9-8726-eed5622dd966"),
    ("CrossBorderLaw", "CrossBorderLaw"), ("", None), (None, None)])
def test_a_reference_has_one_form(said, plain):
    assert ted_rows.plain_reference(said) == plain


def test_what_cannot_be_read_is_counted():
    read, unreadable = ted_rows.read_many([xml("eforms_2026"), b"<broken", b"<Other/>"])
    assert len(read) == 1
    assert unreadable == 2


def test_the_text_of_a_notice_holds_no_nul():
    assert ted_rows._storable("a\x00b\\u0000") == "ab"  # pylint: disable=protected-access


def test_months_run_to_the_last_whole_one():
    months = load_ted_notices.months(date(2012, 2, 14))
    assert months[0] == "2011-01"
    assert months[-1] == "2012-01"
    assert len(months) == 13


def _tar(files: dict[str, bytes], mode: str = "w:gz") -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode=mode) as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def test_a_package_holds_notices_or_days_of_them():
    flat = _tar({"1.xml": b"<a/>", "readme.txt": b"x"})
    nested = _tar({"0601.tar.gz": _tar({"06/1.xml": b"<a/>", "06/2.xml": b"<b/>"})})
    assert list(load_ted_notices.package_xml(io.BytesIO(flat))) == [b"<a/>"]
    assert list(load_ted_notices.package_xml(io.BytesIO(nested))) == [b"<a/>", b"<b/>"]


def test_the_raw_store_gives_what_came_since():
    def stored(name, day):
        return SimpleNamespace(object_name=name, last_modified=datetime(2026, 12, day,
                                                                        tzinfo=timezone.utc))
    client = MagicMock()
    client.list_objects.return_value = [stored("1-2026.xml.gz", 1), stored("2-2026.xml.gz", 3)]
    client.get_object.return_value.read.return_value = gzip.compress(b"<a/>")
    since = datetime(2026, 12, 1, tzinfo=timezone.utc)
    got = list(TedRawStore(client, "ted-raw").iter_since(since))
    assert got == [(datetime(2026, 12, 3, tzinfo=timezone.utc), b"<a/>")]


@pytest.fixture
def conn():
    """A store with an empty ``ted`` schema."""
    with psycopg.connect(DSN, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS ted CASCADE")
        store.ensure_schema(connection)
        store.ensure_schema(connection)  # again: nothing to do
        yield connection


def _count(conn, table):
    return conn.execute(f"SELECT count(*) FROM ted.{table}").fetchone()[0]


@needs_db
def test_the_notices_are_stored_whole_and_a_second_load_changes_nothing(conn):
    documents = [xml(name) for name in ALL]
    first = load_ted_notices.load(conn, documents)
    assert first["notices"] == len(ALL)
    assert first["parties"] == _count(conn, "party") > len(ALL)
    with ProcessPoolExecutor(2) as pool:
        assert load_ted_notices.load(conn, documents + documents, pool)["read"] == 2 * len(ALL)
    assert _count(conn, "notice") == len(ALL)
    assert _count(conn, "party") == first["parties"]
    # a field nobody mapped is a query away
    size = conn.execute(
        "SELECT jsonb_path_query_first(doc, '$.**.CompanySizeCode.\"#\"') #>> '{}' "
        "FROM ted.notice WHERE notice_id = %s", (notice("eforms_2026")["notice_id"],)).fetchone()[0]
    assert size in {p["size"] for p in parties("eforms_2026")}


def _version(rows: ted_rows.Rows, version: int, title: str, keep: int) -> ted_rows.Rows:
    row = dict(zip(ted_rows.NOTICE_COLUMNS, rows.notice), version=version, title=title,
               doc=json.dumps({"v": version}))
    return ted_rows.Rows(tuple(row.values()), rows.parties[:keep])


@needs_db
def test_the_newest_version_of_a_notice_stays(conn):
    rows = ted_rows.read(xml("eforms_2026"))
    second, first = _version(rows, 2, "second", 1), _version(rows, 1, "first", 2)
    assert store.write(conn, [second, first])["notices"] == 1   # in one batch, any order
    assert store.write(conn, [first])["older"] == 1             # and in a later one
    assert conn.execute("SELECT version, title, doc->>'v' FROM ted.notice").fetchall() == [
        (2, "second", "2")]
    assert _count(conn, "party") == 1
    store.write(conn, [_version(rows, 3, "third", 2)])
    assert _count(conn, "party") == 2


@needs_db
@pytest.mark.usefixtures("conn")
def test_a_month_is_read_once_per_parser(monkeypatch):
    package = _tar({f"{i}.xml": xml(name) for i, name in enumerate(ALL)})
    raw = MagicMock()
    stored = datetime(2099, 3, 2, 5, tzinfo=timezone.utc)
    raw.iter_since.return_value = [(stored, xml("eforms_2026"))]
    read = []

    def download(year, month, scratch, _packages):
        read.append(f"{year}-{month:02d}")
        path = scratch / "package.tar.gz"
        path.write_bytes(package)
        return path

    monkeypatch.setattr(load_ted_notices, "_download_monthly", download)
    monkeypatch.setattr(load_ted_notices, "months", lambda _until: ["2012-01", "2012-02"])
    monkeypatch.setattr(load_ted_notices.TedPackageStore, "from_env", lambda: None)
    monkeypatch.setattr(load_ted_notices.TedRawStore, "from_env", lambda: raw)
    monkeypatch.setenv("STATS_DATABASE_URL", DSN)
    assert load_ted_notices.main([]) == 0
    assert read == ["2012-01", "2012-02"]
    assert load_ted_notices.main([]) == 0
    assert read == ["2012-01", "2012-02"]
    assert raw.iter_since.call_args.args[0] == stored   # goes on where it stopped
    assert load_ted_notices.main(["--months", "2012-02", "--workers", "2"]) == 0
    assert read[-1] == "2012-02"
    assert "1 months" in load_ted_notices.LAST_SUMMARY
    monkeypatch.setattr(load_ted_notices, "parser_version", lambda: "99")
    assert load_ted_notices.main(["--packages-only", "--newest-first"]) == 0
    assert read[-2:] == ["2012-02", "2012-01"]


@needs_db
def test_a_month_that_cannot_be_read_fails_the_run(conn, monkeypatch):
    def download(_year, _month, scratch, _packages):
        path = scratch / "package.tar.gz"
        path.write_bytes(_tar({"1.xml": b"<broken", "2.xml": xml("eforms_2026")}))
        return path

    monkeypatch.setattr(load_ted_notices, "_download_monthly", download)
    monkeypatch.setattr(load_ted_notices.TedPackageStore, "from_env", lambda: None)
    monkeypatch.setenv("STATS_DATABASE_URL", DSN)
    assert load_ted_notices.main(["--months", "2012-02"]) == 1
    assert "too many unreadable in 2012-02" in load_ted_notices.LAST_SUMMARY
    assert _count(conn, "source") == 0
