"""A company's Ownership tab: the graph reader in one vocabulary, the declared
changes behind AMF's stakes, and the endpoint that serves both."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

import datetime as dt
import json

import psycopg
import pytest

from src.api.routers import company_ownership as router
from src.api.routers import countries as c
from src.data import ownership_declared as declared
from src.data.graph import company_ownership as own
from tests.dishka_fixtures import cleanup_dishka, make_test_client

DIOR = {"kind": "company", "id": "dior", "name": "CHRISTIAN DIOR", "country": "FRA"}
AGACHE = {"kind": "company", "id": "agache", "name": "AGACHE", "country": "FRA"}
MARTINS = {"kind": "person", "id": "p-1", "name": "Mārtiņš Balodis", "country": "LVA"}
AMF_STAKE = {"pct_capital": 96.65, "pct_votes": 97.76, "shares": 174.0, "votes": None,
             "as_of": "2026-11-26", "current": True, "source_dataset": "amf-bdif",
             "notice": "226C2001"}
INFOFIN_STAKES = [
    {"as_of": "2020-12-31", "year_only": True, "shares": 1000.0, "pct_capital": 5.1,
     "file": "MAN/2021/04/FCMAN1_20210414.pdf", "page": 95},
    {"as_of": "2021-12-31", "year_only": False, "shares": 1200.0, "pct_capital": 6.0,
     "pct_votes": 6.2, "file": "MAN/2022/04/FCMAN2_20220420.pdf", "page": 164}]
INFOFIN_STAKE = {"pct_capital": 6.0, "pct_votes": 6.2, "shares": 1200.0, "as_of": "2021-12-31",
                 "year_only": False, "current": True, "source_dataset": "fr-info-financiere",
                 "stakes": json.dumps(INFOFIN_STAKES), "groups": ["Concert Y"],
                 "file": "MAN/2022/04/FCMAN2_20220420.pdf", "page": 164}
LV_STAKE = {"pct_capital": None, "shares": 600.0, "shares_value": "600",
            "shares_currency": "EUR", "role": "OWNER", "valid_from": "2016-02-03",
            "current": True, "source_dataset": "lv_business_register"}


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def data(self):
        return list(self._rows)

    def single(self):
        return self._rows[0] if self._rows else None


class _Session:
    """Answers each ownership query by a phrase only it contains."""

    def __init__(self, found=True):
        listed = {"total": 0, "rows": []}
        self.answers = {
            "apoc.path.subgraphNodes": [{"name": "CHRISTIAN DIOR", "country": "FRA",
                                         "ids": ["e:1", "e:2"], "gids": ["dior", "dior-lei"]}]
            if found else [],
            "AS isins": [{"isins": ["FR0000130403"], "notices": ["226C2001"]}],
            "MATCH (h)-[r:OWNS]->(m)": [{"total": 2, "rows": [
                {"party": AGACHE, "stake": AMF_STAKE, "via": "dior"},
                {"party": MARTINS, "stake": LV_STAKE, "via": "dior-lei"}]}],
            "MATCH (m)-[r:OWNS]->(t)": [{"total": 1, "rows": [
                {"party": {**DIOR, "id": "lvmh", "name": "LVMH"},
                 "stake": {**AMF_STAKE, "pct_capital": 42.48}, "via": "dior"}]}],
            "MATCH (d)-[r:DIRECTS|DIRECTOR_OF]->(m)": [{"total": 1, "rows": [
                {"party": MARTINS, "seat": {"role": "BOARD_MEMBER", "valid_from": "2020-07-13",
                                            "current": False, "valid_to": "2023-01-01",
                                            "source_dataset": "lv_business_register"},
                 "via": "dior-lei"}]}],
            "MATCH (m)-[r:DIRECTOR_OF]->(o)": [listed],
            "MATCH (m)-[r:SUBSIDIARY_OF]->(p)": [{"party": AGACHE,
                                                  "consolidation_type": "direct"}],
            "MATCH (s)-[r:SUBSIDIARY_OF]->(m)": [{"total": 0, "rows": []}],
        }
        self.queries = []

    def run(self, query, **params):
        key = next(k for k in self.answers if k in query)
        self.queries.append((key, params))
        return _Result(self.answers[key])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Neo4j:
    def __init__(self, session):
        self._session = session

    def session(self):
        return self._session


class _Stats:
    configured = True

    def __init__(self, rows=None, error=None):
        self.rows, self.error, self.calls = rows or [], error, []

    def read_rows(self, sql, params):
        self.calls.append((sql, params))
        if self.error:
            raise self.error
        return list(self.rows)


AMF_ROW = {"notice": "226C2001", "date": dt.date(2026, 11, 26), "kind": "crossing",
           "title": "CHRISTIAN DIOR (Euronext Paris)", "declarant": "Agache",
           "holder": "Agache", "direction": "hausse", "crossing_date": dt.date(2026, 11, 20),
           "thresholds": [95], "applies_to": "capital", "pct_capital": 96.65,
           "pct_votes": 97.76, "shares": 174_000_000, "votes": None,
           "path": "2026/226C2001/abc.pdf"}


# ── the graph reader ──────────────────────────────────────────────

def test_each_query_finds_its_answer():
    """The phrases the fake keys on are each in exactly one query."""
    queries = [own.CLASS, own.HISTORY_KEYS, own.OWNERS, own.HOLDINGS, own.DIRECTORS,
               own.BOARD_SEATS, own.PARENTS, own.SUBSIDIARIES]
    for phrase in _Session().answers:
        assert sum(phrase in q for q in queries) == 1, phrase


def test_the_reader_folds_twins_and_reads_one_vocabulary():
    session = _Session()
    out = own.company_ownership(session, "dior")
    assert out["records"] == ["dior", "dior-lei"]
    assert [r["party"]["id"] for r in out["owners"]["items"]] == ["agache", "p-1"]
    assert out["owners"]["total"] == 2
    assert out["holdings"]["items"][0]["stake"]["pct_capital"] == 42.48
    assert out["directors"]["items"][0]["seat"]["current"] is False
    assert out["group"]["parents"] == [{"party": AGACHE, "consolidation_type": "direct"}]
    assert out["_history_keys"] == {"isins": ["FR0000130403"], "notices": ["226C2001"]}
    # every section is read over the twins' element ids
    assert all(p.get("ids") == ["e:1", "e:2"] for k, p in session.queries
               if k != "apoc.path.subgraphNodes")


def test_an_unknown_company_is_none():
    assert own.company_ownership(_Session(found=False), "nobody") is None


def test_stakes_read_both_spellings_and_skip_twins():
    for query in (own.OWNERS, own.HOLDINGS):
        assert "coalesce(r.pct_capital, r.percentage)" in query
        assert "coalesce(r.shares, r.shares_count)" in query
        assert "NOT elementId(" in query
    assert "coalesce(r.current, r.valid_to IS NULL)" in own.DIRECTORS
    assert "h:Person THEN 'person'" in own.OWNERS


def test_an_owners_table_stake_gives_its_history_and_pages():
    row = own._with_history({"party": AGACHE, "stake": dict(INFOFIN_STAKE), "via": "dior"})
    stake = row["stake"]
    assert stake["url"] == ("https://echanges.dila.gouv.fr/OPENDATA/AMF/"
                            "MAN/2022/04/FCMAN2_20220420.pdf#page=164")
    assert [h["as_of"] for h in stake["history"]] == ["2021-12-31", "2020-12-31"]  # newest first
    assert stake["history"][1] == {
        "as_of": "2020-12-31", "year_only": True, "shares": 1000.0, "pct_capital": 5.1,
        "votes": None, "pct_votes": None,
        "url": "https://echanges.dila.gouv.fr/OPENDATA/AMF/MAN/2021/04/FCMAN1_20210414.pdf#page=95"}
    assert stake["groups"] == ["Concert Y"]
    assert not {"stakes", "file", "page"} & stake.keys()


def test_other_stakes_and_bad_history_pass_through():
    assert own._with_history({"party": AGACHE, "stake": None}) == {"party": AGACHE, "stake": None}
    plain = own._with_history({"party": AGACHE, "stake": {**AMF_STAKE, "stakes": None,
                                                         "file": None, "page": None}})
    assert not {"history", "url"} & plain["stake"].keys()
    broken = own._with_history({"party": AGACHE, "stake": {**INFOFIN_STAKE, "stakes": "{nope"}})
    assert broken["stake"]["history"] == []
    assert own.report_url(None, 3) is None
    assert own.report_url("a.pdf", None) == "https://echanges.dila.gouv.fr/OPENDATA/AMF/a.pdf"


# ── declared changes ──────────────────────────────────────────────

def test_amf_notices_come_back_in_the_common_shape():
    stats = _Stats([AMF_ROW])
    rows = declared.declared_changes(stats, ["FR0000130403"], ["226C2001"])
    assert rows == [{
        "dataset": "amf-bdif", "notice": "226C2001", "date": "2026-11-20",
        "kind": "crossing", "title": "CHRISTIAN DIOR (Euronext Paris)", "declarant": "Agache",
        "holder": "Agache", "direction": "up", "thresholds": [95.0], "applies_to": "capital",
        "pct_capital": 96.65, "pct_votes": 97.76, "shares": 174_000_000.0, "votes": None,
        "url": "https://bdif.amf-france.org/back/api/v1/documents/2026/226C2001/abc.pdf"}]
    assert stats.calls[0][1] == {"isins": ["FR0000130403"], "notices": ["226C2001"],
                                 "limit": declared.LIMIT}


def test_the_stored_direction_is_kept():
    """amf.crossing stores up / down, as the parser writes it."""
    rows = declared.declared_changes(_Stats([{**AMF_ROW, "direction": "down"}]), ["X"], [])
    assert rows[0]["direction"] == "down"


def test_no_store_no_keys_or_no_schema_give_no_history():
    assert not declared.declared_changes(None, ["X"], [])
    assert not declared.declared_changes(_Stats([AMF_ROW]), [], [])
    missing = _Stats(error=psycopg.errors.UndefinedTable("relation amf.notice does not exist"))
    assert not declared.declared_changes(missing, ["X"], [])
    broken = _Stats(error=psycopg.OperationalError("store down"))
    assert not declared.declared_changes(broken, ["X"], [])


# ── the endpoint ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _fresh_cache():
    c._cache.clear()
    yield
    c._cache.clear()


@pytest.fixture
def api():
    made = []

    def make(session, stats=None):
        client = make_test_client(neo4j_client=_Neo4j(session))
        client.app.state.fontem_stats_source = stats
        made.append(client)
        return client
    yield make
    for client in made:
        client.app.state.fontem_stats_source = None
    cleanup_dishka()


def test_the_endpoint_serves_the_tab(api):
    resp = api(_Session(), _Stats([AMF_ROW])).get("/companies/dior/ownership")
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "CHRISTIAN DIOR"
    assert body["records"] == ["dior", "dior-lei"]
    assert [r["party"]["kind"] for r in body["owners"]["items"]] == ["company", "person"]
    assert body["declared_changes"][0]["notice"] == "226C2001"
    assert "_history_keys" not in body
    names = [s["name"] for s in body["sources"]]
    assert "AMF, threshold-crossing notices (BDIF)" in names
    assert router._GLEIF["name"] in names                      # the group is shown
    assert any("lv_business_register" in (s.get("url") or "") or "Latvia" in s["name"]
               for s in body["sources"])


def test_owners_tables_are_credited_to_the_filings_not_opensanctions(api):
    session = _Session()
    session.answers["MATCH (h)-[r:OWNS]->(m)"] = [{"total": 1, "rows": [
        {"party": AGACHE, "stake": dict(INFOFIN_STAKE), "via": "dior"}]}]
    body = api(session, None).get("/companies/dior/ownership").json()
    owner = body["owners"]["items"][0]["stake"]
    assert len(owner["history"]) == 2
    assert owner["url"].endswith("#page=164")
    names = [s["name"] for s in body["sources"]]
    assert any("Info-financière" in n for n in names), names
    assert not any(n.startswith("fr-info-financiere") for n in names), names


def test_without_the_stats_store_the_tab_still_renders(api):
    body = api(_Session(), None).get("/companies/dior/ownership").json()
    assert body["declared_changes"] == []
    assert body["owners"]["total"] == 2


def test_an_unknown_company_is_404(api):
    assert api(_Session(found=False)).get("/companies/nobody/ownership").status_code == 404


def test_answers_are_cached_per_company(api):
    session = _Session()
    client = api(session, _Stats())
    client.get("/companies/dior/ownership")
    n = len(session.queries)
    client.get("/companies/dior/ownership")
    assert len(session.queries) == n
