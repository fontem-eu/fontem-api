"""France's regulated information (DILA info-financière): index, cache, graph.

The fixtures are real records of the index, exported 2026-12-16: a results
release filed under two types, Christian Dior SE's ESEF annual report, a
correction, a unit of 2012 without a sending date, one without an LEI.
"""
# pylint: disable=redefined-outer-name
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from fontem_event_schemas import validate

from src.data_quality.assertions.catalog import ASSERTIONS
from src.etl import load_info_financiere as job
from src.etl.dry_run_log import DryRunEventLog
from src.infofin import cache, graph, index, issuers
from tests.test_ted_notices import DSN, needs_db

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "infofin"
UNIT = dict(zip(index.COLUMNS, [None] * len(index.COLUMNS)))
DIOR = "b0f5a7d1-0000-5000-8000-000000000001"


def record(name: str) -> dict:
    """A fixture's record."""
    return json.loads((FIXTURES / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()[0])


def unit(name: str) -> dict:
    """A fixture's row, by column."""
    return dict(zip(index.COLUMNS, index.row(record(name))))


def test_a_release_filed_under_two_types_keeps_both():
    u = unit("press")
    assert (u["agent"], u["uin"]) == ("MKW", "117523_20261216")
    assert u["type_codes"] == ["001006", "001007"]
    assert u["type_code"] == "001006"
    assert u["lei"] == "969500A4R8HLXMZQDT80"
    assert u["isin"] == "FR0013482791"
    assert u["language"] == "en"
    assert u["format"] == "pdf"
    assert u["file"] == "MKW/2026/12/FCMKW117523_20261216.pdf"
    assert "Bloomberg" in u["distribution"]
    assert u["status"] == "NEW"
    assert json.loads(u["raw"]) == record("press")


def test_an_annual_report_is_an_esef_zip():
    u = unit("esef")
    assert u["issuer"] == "CHRISTIAN DIOR SE"
    assert u["lei"] == "969500WESYQMQ1F2C272"
    assert u["type_code"] == "003000"
    assert u["format"] == "zip"


def test_a_correction_names_the_unit_it_corrects():
    u = unit("rectif")
    assert u["status"] == "REC"
    assert u["amends"] == "BWR/170210_20261110"


@pytest.mark.parametrize("rel, agent, want", [
    ("MDBWR170210_20261110.xml", "BWR", "BWR/170210_20261110"),
    ("MDMKW001234_20250101.XML", "BWR", "MKW/001234_20250101"),
    ("", "BWR", None), ("whatever.xml", "BWR", None),
])
def test_an_amended_unit_is_read_from_its_metadata_file_name(rel, agent, want):
    rec = {"informationdeposee_inf_upg_inf_inf_upg_rel": rel,
           "identificationdiffuseur_idi_cod_dif": agent}
    assert index.amended_key(rec) == want


def test_an_old_unit_without_dates_or_lei_is_kept():
    u = unit("old")
    assert u["sent_to_amf"] is None
    assert u["transmitted"]
    assert u["lei"] is None
    assert u["issuer"] == "IPSOGEN"


def test_placeholders_are_no_values():
    rec = {**record("nolei"), "identificationsociete_iso_cd_isi": "999999999999",
           "identificationsociete_iso_code_tkr_iso_cd_tkr": "99999999",
           "uin_dat_mar": "9999-01-01T00:00:00+00:00"}
    u = dict(zip(index.COLUMNS, index.row(rec)))
    assert u["isin"] is None
    assert u["ticker"] is None
    assert u["sent_to_market"] is None


def test_a_unit_without_its_agent_code_takes_it_from_its_file():
    rec = {**record("old"), "identificationdiffuseur_idi_cod_dif": None,
           "uin_idt_uin": "MAN20090114_080157",
           "fichierdecontenu_inf_fic_nom": "NDF/2009/01/FCNDFMAN20090114_080157.doc"}
    u = dict(zip(index.COLUMNS, index.row(rec)))
    assert (u["agent"], u["uin"], u["format"]) == ("NDF", "MAN20090114_080157", "doc")


def test_a_unit_kept_from_the_market_is_dated_by_its_sending_to_the_amf():
    """01/01/8888 Paris time ("not released to the market") comes as 8887-12-31 UTC."""
    rec = {**record("press"), "uin_dat_mar": "8887-12-31T23:00:00+00:00"}
    u = dict(zip(index.COLUMNS, index.row(rec)))
    assert u["sent_to_market"] is None
    stored = {**u, "sent_to_market": datetime(8887, 12, 31, 23, tzinfo=timezone.utc)}
    body = graph.payload(stored, None)
    validate("UpsertDisclosure", 1, body)
    assert body["year"] == 2026
    assert "sent_to_market" not in body["details"]


def test_a_record_without_its_keys_is_not_a_unit():
    assert index.row({"uin_idt_uin": "1"}) is None


def test_a_unit_becomes_a_disclosure_with_every_field():
    body = graph.payload({**unit("press"), "digest": None},
                         graph.Filer("5a0c3f9e-46a4-5d5b-9a43-1d1c6b2a0001"))
    validate("UpsertDisclosure", 1, body)
    assert body["system"] == "fr-info-financiere"
    assert body["disclosure_id"] == "MKW/117523_20261216"
    assert body["filed_date"] == "2026-12-16"
    assert body["year"] == 2026
    assert body["title_lang"] == "en"
    assert body["disclosure_type"] == "001006"
    assert body["url"].endswith("/OPENDATA/AMF/MKW/2026/12/FCMKW117523_20261216.pdf")
    details = body["details"]
    assert details["type_codes"] == "001006,001007"
    assert details["issuer_lei"] == "969500A4R8HLXMZQDT80"
    assert all(not isinstance(v, (list, dict)) for v in details.values())  # the sink keeps scalars


def test_a_unit_is_dated_by_its_release_to_the_market():
    body = graph.payload(unit("old"), None)  # no date of sending to the AMF
    validate("UpsertDisclosure", 1, body)
    assert body["filed_date"] == "2012-01-05"
    assert "company_gmr_id" not in body
    assert body["details"]["transmitted"].startswith("2012-01-04")


class _Graph:
    """The graph's answers to the company look-ups."""

    def __init__(self, by_lei=None, by_isin=None, registered=()):
        self.by_lei, self.by_isin = by_lei or {}, by_isin or {}
        self.registered = registered

    def session(self):
        return self

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, cypher, **params):
        if cypher in (issuers.BY_LEI, issuers.BY_REGISTER):
            return [r for r in self.registered if r["value"] in params["values"]]
        if cypher is graph.COMPANIES_BY_LEI:
            return [{"lei": k, **_held(v)} for k, v in self.by_lei.items() if k in params["leis"]]
        return [{"isin": k, **_held(v)} for k, v in self.by_isin.items() if k in params["isins"]]


def _held(company) -> dict:
    """A company the graph holds: its id, or (id, French register number)."""
    gmr_id, registered_as = company if isinstance(company, tuple) else (company, None)
    return {"gmr_id": gmr_id, "registered_as": registered_as,
            "country": "FRA" if registered_as else None, "company_lei": None}


def test_a_company_is_found_by_lei_else_by_isin():
    units = [unit("esef"), unit("nolei"), unit("old")]
    found = graph.companies(_Graph({"969500WESYQMQ1F2C272": DIOR},
                                   {units[1]["isin"]: "c-isin"}), units)
    assert found == {("MKW", units[0]["uin"]): graph.Filer(DIOR),
                     ("MKW", units[1]["uin"]): graph.Filer("c-isin")}


IPSOGEN_LEI = "969500IPSOGEN0000L01"


def test_an_older_unit_is_filed_by_the_only_lei_its_issuer_gives():
    old = unit("old")  # IPSOGEN, 2012: no LEI, an ISIN the graph does not list
    key = (old["agent"], old["uin"])
    by_issuer = {"IPSOGEN": IPSOGEN_LEI}
    assert graph.companies(_Graph({IPSOGEN_LEI: "c-ipso"}), [old], by_issuer) == {
        key: graph.Filer("c-ipso", inferred_lei=IPSOGEN_LEI)}
    # a listed ISIN still comes first, and an LEI the graph does not hold files nothing
    assert graph.companies(_Graph({IPSOGEN_LEI: "c-ipso"}, {old["isin"]: "c-isin"}),
                           [old], by_issuer) == {key: graph.Filer("c-isin")}
    assert not graph.companies(_Graph(), [old], by_issuer)
    assert not graph.companies(_Graph({IPSOGEN_LEI: "c-ipso"}), [old])


def test_a_unit_is_filed_last_by_the_number_its_issuers_documents_print():
    old = unit("old")
    key = (old["agent"], old["uin"])
    named = issuers.Documents(named={"IPSOGEN": issuers.Named("c-printed", "FRA 424462935")})
    assert graph.companies(_Graph(), [old], {}, named) == {
        key: graph.Filer("c-printed", printed="FRA 424462935")}
    assert graph.companies(_Graph({IPSOGEN_LEI: "c-ipso"}), [old], {"IPSOGEN": IPSOGEN_LEI},
                           named)[key].company == "c-ipso"
    assert not graph.companies(_Graph(), [{**old, "lei": IPSOGEN_LEI}], {}, named)
    body = graph.payload(old, graph.Filer("c-printed", printed="FRA 424462935"))
    validate("UpsertDisclosure", 1, body)
    assert body["details"]["issuer_number_printed"] == "FRA 424462935"
    assert "issuer_number_printed" not in graph.payload(old, graph.Filer("c"))["details"]


SCI_LEI, ATLAND = "969500BCDBDK42PWJA29", issuers.Named("c-atland", "FRA 598500775", 31)
SCI = ("c-sci", "799 090 204")


def test_an_lei_the_documents_overrule_files_by_the_company_they_name():
    """2019-2026: DILA gave Atland's units the LEI of its subsidiary SCI
    Foncière Atland Stains; the older ones took it as their issuer's only LEI."""
    given = {**unit("nolei"), "issuer": "ATLAND", "lei": SCI_LEI}
    older = {**unit("old"), "issuer": "FONCIERE ATLAND"}
    documents = issuers.Documents(overruled={SCI_LEI: ATLAND})
    found = graph.companies(_Graph({SCI_LEI: SCI}), [given, older],
                            {"FONCIERE ATLAND": SCI_LEI}, documents)
    want = graph.Filer("c-atland", printed="FRA 598500775", overruled="lei")
    assert found == {(u["agent"], u["uin"]): want for u in (given, older)}
    body = graph.payload(given, want)
    validate("UpsertDisclosure", 1, body)
    assert (body["company_gmr_id"], body["details"]["issuer_lei"],
            body["details"]["issuer_overruled"]) == ("c-atland", SCI_LEI, "lei")
    assert "issuer_overruled" not in graph.payload(given, graph.Filer("c"))["details"]


CDN = issuers.Named("c-cdn", "FRA 456504851", 20)
CDN_PRINTS = frozenset({("register", "456504851")})


def test_an_isin_the_documents_overrule_files_by_the_company_they_name():
    """CREDIT DU NORD's units, 2008-2012, listed under a regional Crédit
    Agricole's ISIN; their documents print Crédit du Nord's SIREN, never its."""
    cdn = {**unit("nolei"), "issuer": "CREDIT DU NORD"}
    key = (cdn["agent"], cdn["uin"])
    held = _Graph(by_isin={cdn["isin"]: ("c-crca", "440676559")})
    documents = issuers.Documents(named={"CREDIT DU NORD": CDN},
                                  printed={"CREDIT DU NORD": CDN_PRINTS})
    assert graph.companies(held, [cdn], {}, documents) == {
        key: graph.Filer("c-cdn", printed="FRA 456504851", overruled="isin")}


@pytest.mark.parametrize("held, printed, named", [
    (("c-crca", "440676559"), CDN_PRINTS | {("register", "440676559")}, CDN),
    ("c-crca", CDN_PRINTS, CDN),          # no number of its own to look for: it stays
    (("c-cdn", "456504851"), CDN_PRINTS, CDN),
    # PARFUMS JACQUES BOGART: another Bogart company's SIREN, on page 31 of one document
    (("c-crca", "440676559"), CDN_PRINTS, issuers.Named("c-cdn", "FRA 456504851", 2)),
])
def test_a_company_whose_number_the_documents_print_keeps_its_units(held, printed, named):
    cdn = {**unit("nolei"), "issuer": "CREDIT DU NORD"}
    documents = issuers.Documents(named={"CREDIT DU NORD": named},
                                  printed={"CREDIT DU NORD": printed})
    found = graph.companies(_Graph(by_isin={cdn["isin"]: held}), [cdn], {}, documents)
    assert found[(cdn["agent"], cdn["uin"])].overruled is None


def test_an_lei_issuers_lei_files_nothing():
    solvay = {**unit("nolei"), "issuer": "SOLVAY FINANCE SA", "lei": "EVK05KS7XY1DEII3R011"}
    bed = _Graph({"EVK05KS7XY1DEII3R011": "business-entity-data"})
    assert not graph.companies(bed, [solvay])
    older = {**solvay, "lei": None}
    assert not graph.companies(bed, [older], {"SOLVAY FINANCE SA": "EVK05KS7XY1DEII3R011"})


def test_the_inferred_lei_is_said_only_where_it_filed_the_unit():
    body = graph.payload(unit("old"), graph.Filer("c-ipso", inferred_lei=IPSOGEN_LEI))
    validate("UpsertDisclosure", 1, body)
    assert body["details"]["issuer_lei_inferred"] == IPSOGEN_LEI
    assert "issuer_lei_inferred" not in graph.payload(unit("old"), None)["details"]


def test_the_dq_check_skips_the_leis_that_are_not_issuers():
    check = next(a for a in ASSERTIONS if a.id == "stats.infofin_issuer_lei_linked")
    assert all(f"'{lei}'" in check.query for lei in graph.NOT_ISSUERS)


class _Answers:
    """DILA's answers, one per request, in order."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def get(self, url, timeout):  # pylint: disable=unused-argument
        self.asked.append(url)
        status, body = self.answers.pop(0)
        return SimpleNamespace(status_code=status, content=body)


def test_a_refused_file_is_asked_again_and_a_missing_one_is_not():
    waits = []
    assert cache.download(_Answers((503, b""), (200, b"%PDF")), "A/x.pdf",
                          sleep=waits.append) == (200, b"%PDF")
    assert waits == [cache.RETRY_WAITS[0]]
    assert cache.download(_Answers((404, b"")), "A/y.pdf", sleep=waits.append) == (404, None)
    session = _Answers(*[(503, b"")] * (len(cache.RETRY_WAITS) + 1))
    assert cache.download(session, "A/z.pdf", sleep=lambda _s: None) == (503, None)
    assert len(session.asked) == len(cache.RETRY_WAITS) + 1


@pytest.fixture
def conn():
    """A store with an empty ``infofin`` schema."""
    with psycopg.connect(DSN, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS infofin CASCADE")
        index.ensure_schema(connection)
        index.ensure_schema(connection)  # again: nothing to do
        cache.ensure_schema(connection)
        graph.ensure_schema(connection)
        yield connection


ALL = ("press", "esef", "rectif", "old", "nolei")


@needs_db
def test_a_second_read_of_the_index_changes_nothing(conn):
    first = index.write(conn, [record(n) for n in ALL])
    assert (first.read, first.changed, first.unkeyed) == (5, 5, 0)
    assert index.write(conn, [record(n) for n in ALL]).changed == 0
    changed = {**record("press"), "informationdeposee_inf_tit_inf": "Corrected title"}
    assert index.write(conn, [changed]).changed == 1
    title = conn.execute("SELECT title FROM infofin.unit WHERE uin = '117523_20261216'").fetchone()
    assert title == ("Corrected title",)
    # a corrected reader rewrites the rows it reads differently, the record unchanged
    conn.execute("UPDATE infofin.unit SET sent_to_market = '8887-12-31T23:00:00Z'")
    assert index.write(conn, [record(n) for n in ALL]).changed == 5


class _Store:
    """The object store, in memory."""

    def __init__(self):
        self.kept = {}

    def put(self, path, data):
        self.kept[path] = data


@needs_db
def test_files_are_fetched_once_esef_first(conn):
    index.write(conn, [record(n) for n in ALL])
    paths = cache.missing(conn, limit=10)
    assert paths[0].endswith(".zip")
    assert len(paths) == 5
    store = _Store()
    answers = _Answers((200, b"PK zip"), (404, b""), *[(200, b"%PDF")] * 3)
    counts = cache.fetch(conn, store, answers, paths, pause=0, sleep=lambda _s: None)
    assert (counts["kept"], counts["absent"]) == (4, 1)
    assert store.kept[paths[0]] == b"PK zip"
    assert cache.missing(conn, limit=10) == []  # the absent one is not asked for again


class _Log:
    """An event log that keeps what it is given."""

    def __init__(self):
        self.events = []

    def batch(self, _batch_id, producer):  # pylint: disable=unused-argument
        log = self

        class _Batch:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def upsert(self, event_type, iri, domain, payload):  # pylint: disable=unused-argument
                log.events.append(payload)
        return _Batch()


@needs_db
def test_older_units_take_their_issuers_only_lei_and_none_of_two(conn):
    ipsogen = {**record("press"), "uin_idt_uin": "900001_20200101",
               "identificationsociete_iso_nom_soc": "IPSOGEN",
               "identificationsociete_iso_cd_lei": IPSOGEN_LEI}
    index.write(conn, [record(n) for n in ALL] + [ipsogen])
    assert graph.issuer_leis(conn)["IPSOGEN"] == IPSOGEN_LEI
    log = _Log()
    counts = job.step_graph(conn, _Graph({IPSOGEN_LEI: "c-ipso"}), log)
    assert counts["by_issuer_lei"] == 1
    filed = [e for e in log.events if e.get("company_gmr_id") == "c-ipso"]
    assert {e["details"].get("issuer_lei_inferred") for e in filed} == {None, IPSOGEN_LEI}
    other = {**ipsogen, "uin_idt_uin": "900002_20210101",
             "identificationsociete_iso_cd_lei": "969500IPSOGEN0000L02"}
    index.write(conn, [other])
    assert "IPSOGEN" not in graph.issuer_leis(conn)


@needs_db
def test_the_graph_is_told_once_and_again_when_a_company_appears(conn):
    index.write(conn, [record(n) for n in ALL])
    log = _Log()
    first = job.step_graph(conn, _Graph(), log)
    assert first["emitted"] == 5
    assert first["without_company"] == 5
    assert job.step_graph(conn, _Graph(), log)["emitted"] == 0
    third = job.step_graph(conn, _Graph({"969500WESYQMQ1F2C272": DIOR}), log)
    assert third["emitted"] == 1
    assert log.events[-1]["company_gmr_id"] == DIOR
    nolei = _Graph({"969500WESYQMQ1F2C272": DIOR}, {unit("nolei")["isin"]: "c-isin"})
    assert job.step_graph(conn, nolei, DryRunEventLog())["emitted"] == 1
    assert job.step_graph(conn, nolei, log)["emitted"] == 1  # the dry run noted nothing


@needs_db
def test_again_every_unit_is_checked_and_only_a_changed_one_is_emitted(conn):
    index.write(conn, [record(n) for n in ALL])
    log = _Log()
    job.step_graph(conn, _Graph({"969500WESYQMQ1F2C272": DIOR}), log)
    moved = _Graph({"969500WESYQMQ1F2C272": "c-other"})
    assert job.step_graph(conn, moved, log)["emitted"] == 0
    again = job.step_graph(conn, moved, log, again=True)
    assert (again["emitted"], again["unchanged"]) == (1, 4)
    assert log.events[-1]["company_gmr_id"] == "c-other"


class _Api:
    """DILA's index API: the count, and exports cut short ``cut`` times."""

    def __init__(self, records, cut):
        self.records, self.cut, self.exports = records, cut, 0

    def get(self, url, timeout, stream=False):  # pylint: disable=unused-argument
        if "/records?" in url:
            return SimpleNamespace(raise_for_status=lambda: None,
                                   json=lambda: {"total_count": len(self.records)})
        if index.TYPE_DATASET in url:
            return SimpleNamespace(raise_for_status=lambda: None, iter_lines=lambda: [])
        self.exports += 1
        lines = [json.dumps(r) for r in self.records]
        if self.exports <= self.cut:
            lines = lines[:2]
        return _Stream(lines)


class _Stream(SimpleNamespace):
    """A streamed export."""

    def __init__(self, lines):
        super().__init__(raise_for_status=lambda: None, iter_lines=lambda: iter(lines))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@needs_db
def test_an_export_cut_short_is_read_again_then_fails_the_run(conn):
    api = _Api([record(n) for n in ALL], cut=1)
    counts = job.step_index(conn, api, full=True, sample=None)
    assert (counts["read"], api.exports) == (5, 2)
    short = _Api([record(n) for n in ALL], cut=9)
    with pytest.raises(RuntimeError, match="short after 3 reads"):
        job.step_index(conn, short, full=True, sample=None)


@needs_db
def test_one_files_run_at_a_time(conn, monkeypatch):
    index.write(conn, [record(n) for n in ALL])
    monkeypatch.setattr(cache.Cache, "from_env", classmethod(lambda cls: _Store()))
    with psycopg.connect(DSN, autocommit=True) as other:
        other.execute("SELECT pg_advisory_lock(%s)", (job.FILES_LOCK,))
        busy = job.step_files(conn, _Answers(), max_files=10, pause=0, formats=None)
        assert busy == {"skipped_busy": 1}
        other.execute("SELECT pg_advisory_unlock(%s)", (job.FILES_LOCK,))
    answers = _Answers(*[(200, b"x")] * 5)
    assert job.step_files(conn, answers, max_files=10, pause=0, formats=None)["kept"] == 5
