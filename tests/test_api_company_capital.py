"""A company's capital from its filings: the reader's shapes and the endpoint."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

import datetime as dt
from decimal import Decimal

import psycopg
import pytest

from src.api.routers import company_capital as router
from src.api.routers import countries as c
from src.data import company_capital as cap
from tests.dishka_fixtures import cleanup_dishka, make_test_client

D = dt.date
PDF = "https://echanges.dila.gouv.fr/OPENDATA/AMF/"
COUNT = {"count_date": D(2026, 11, 30), "shares": 83_814_526, "votes_gross": 132_075_442,
         "votes_net": 130_696_243, "votes": None, "shares_without_votes": None,
         "consistent": True, "file": "MKW/2026/12/FCMKW1.pdf", "page": 1}
CHECKS = '{"sum": true, "pct": true}'


def _holder(name, pct, **row):
    return {"as_of": D(2025, 12, 31), "year_only": False, "name": name, "kind": "holder",
            "party": None, "grp": None, "shares": Decimal("100"), "pct_capital": Decimal(pct),
            "votes": None, "pct_votes": None, "votes_net": None, "pct_votes_net": None,
            "consistent": True, "checks": CHECKS, "total_shares": Decimal("1000"),
            "file": "MAN/2026/04/r.pdf", "page": 12, **row}


HOLDERS = [
    _holder("Public", "40", kind="public"),
    _holder("Jean Dupont", "10", grp="Famille Dupont", party="person"),
    _holder("Famille Dupont", "55", kind="group", party="family"),
    _holder("Holding Dupont SAS", "45", grp="Famille Dupont", party="company"),
    _holder("Autodétention", "5", kind="treasury", page=13),
    _holder("Mayroy", "68", as_of=D(2011, 12, 31)),
]
PROGRAMME = {"meeting": D(2026, 5, 20), "max_percent": Decimal("10"), "max_shares": 8_000_000,
             "max_price": Decimal("180"), "max_amount": None, "months": 18,
             "held_shares": 1_000_000, "held_percent": Decimal("1.2"),
             "file": "BRP/2026/05/p.pdf", "page": 2}
POSITION = {"position_date": D(2026, 6, 30), "shares": 12_000, "cash": Decimal("2500000.5"),
            "currency": "EUR", "file": "ECO/2026/07/l.pdf", "page": 1}
FLOWS = [
    {"period_start": D(2026, 1, 1), "period_end": D(2026, 6, 30), "side": "buy",
     "shares": 83_572, "amount": Decimal("1542056"), "trades": 862, "currency": "EUR",
     "file": "ECO/2026/07/l.pdf", "page": 1},
    {"period_start": D(2026, 1, 1), "period_end": D(2026, 6, 30), "side": "sell",
     "shares": 97_665, "amount": Decimal("1813282"), "trades": 746, "currency": "EUR",
     "file": "ECO/2026/07/l.pdf", "page": 1},
]
MONTH = {"month": D(2026, 11, 1), "side": "buy", "shares": 20_000, "amount": Decimal("3000000"),
         "days": 12}


class _Stats:
    """Answers each read by the table it names."""
    configured = True

    def __init__(self, error=None, empty=False):
        self.error, self.calls = error, []
        self.answers = {} if empty else {
            "company_share_count": [COUNT], "company_shareholder": HOLDERS,
            "buyback_programme": [PROGRAMME], "buyback_position": [POSITION],
            "buyback_flow": FLOWS, "buyback_trade": [MONTH]}

    def read_rows(self, sql, params):
        self.calls.append((sql, params))
        if self.error:
            raise self.error
        return next((rows for table, rows in self.answers.items() if f"infofin.{table}" in sql),
                    [])


def test_each_read_names_one_table():
    reads = [cap.SHARE_COUNTS, cap.OWNERS_TABLES, cap.PROGRAMMES, cap.POSITIONS, cap.PERIODS,
             cap.MONTHLY_TRADES]
    for table in _Stats().answers:
        assert sum(f"infofin.{table}" in q for q in reads) == 1, table


def test_share_counts_link_their_notice():
    out = cap.company_capital(_Stats(), ["ipsen"])
    assert out["share_counts"] == [{
        "date": "2026-11-30", "shares": 83_814_526.0, "votes_gross": 132_075_442.0,
        "votes_net": 130_696_243.0, "votes": None, "without_votes": None, "consistent": True,
        "url": f"{PDF}MKW/2026/12/FCMKW1.pdf#page=1"}]


def test_owners_tables_come_one_a_date_members_under_their_group():
    tables = cap.company_capital(_Stats(), ["ipsen"])["owners_tables"]
    assert [t["date"] for t in tables] == ["2025-12-31", "2011-12-31"]
    latest = tables[0]
    assert [r["name"] for r in latest["rows"]] == [
        "Famille Dupont", "Holding Dupont SAS", "Jean Dupont", "Public", "Autodétention"]
    assert [r["party"] for r in latest["rows"][:3]] == ["family", "company", "person"]
    assert latest["rows"][1]["group"] == "Famille Dupont"
    assert latest["url"] == f"{PDF}MAN/2026/04/r.pdf#page=12"   # the page most rows are on
    assert latest["checks_hold"] is True
    assert latest["total_shares"] == 1000.0


def test_a_member_without_its_group_row_is_still_shown():
    rows = cap._ordered([{"name": "A", "group": "Concert Z", "pct_capital": 3.0,
                          "pct_votes": None},
                         {"name": "B", "group": None, "pct_capital": None, "pct_votes": 9.0}])
    assert [r["name"] for r in rows] == ["B", "A"]


def test_checks_read_as_they_are_stored():
    assert cap._checks_hold({"a": True, "b": False}) is False
    assert cap._checks_hold('{"a": true}') is True
    assert cap._checks_hold("not json") is None
    assert cap._checks_hold({}) is None


def test_buybacks_give_programmes_balances_periods_and_months():
    buybacks = cap.company_capital(_Stats(), ["ipsen"])["buybacks"]
    assert buybacks["programmes"][0]["meeting"] == "2026-05-20"
    assert buybacks["programmes"][0]["max_shares"] == 8_000_000.0
    assert buybacks["positions"] == [{"date": "2026-06-30", "shares": 12_000.0,
                                      "cash": 2_500_000.5, "currency": "EUR",
                                      "url": f"{PDF}ECO/2026/07/l.pdf#page=1"}]
    assert buybacks["periods"] == [{
        "start": "2026-01-01", "end": "2026-06-30", "currency": "EUR",
        "bought": {"shares": 83_572.0, "amount": 1_542_056.0, "trades": 862},
        "sold": {"shares": 97_665.0, "amount": 1_813_282.0, "trades": 746},
        "url": f"{PDF}ECO/2026/07/l.pdf#page=1"}]
    assert buybacks["monthly"] == [{"month": "2026-11", "side": "buy", "shares": 20_000.0,
                                    "amount": 3_000_000.0, "days": 12, "average_price": 150.0}]


def test_trades_count_once_and_skip_annex_lines():
    assert "DISTINCT ON (t.day, t.side, coalesce(t.venue, ''), t.shares, t.price)" in \
        cap.MONTHLY_TRADES
    assert "NOT t.single" in cap.MONTHLY_TRADES
    assert "DISTINCT ON (f.period_end, f.period_start, f.side)" in cap.PERIODS


def test_reads_are_over_every_record_of_the_company():
    stats = _Stats()
    cap.company_capital(stats, ["a", "b"])
    assert len(stats.calls) == 6
    assert all(params["gids"] == ["a", "b"] for _, params in stats.calls)


def test_no_store_no_records_or_no_schema_give_empty_lists():
    empty = {"share_counts": [], "owners_tables": [],
             "buybacks": {"programmes": [], "positions": [], "periods": [], "monthly": []}}
    assert cap.company_capital(None, ["a"]) == empty
    assert cap.company_capital(_Stats(), []) == empty
    missing = _Stats(error=psycopg.errors.UndefinedTable("relation infofin.unit does not exist"))
    assert cap.company_capital(missing, ["a"]) == empty
    assert cap.company_capital(_Stats(error=psycopg.OperationalError("down")), ["a"]) == empty


# ── the endpoint ──────────────────────────────────────────────────

class _Result:
    def __init__(self, row):
        self._row = row

    def single(self):
        return self._row


class _Session:
    def __init__(self, found=True):
        self.found, self.queries = found, 0

    def run(self, query, **params):
        assert "apoc.path.subgraphNodes" in query
        assert params == {"gid": "ipsen"}
        self.queries += 1
        return _Result({"name": "IPSEN", "ids": ["e:1"], "gids": ["ipsen", "ipsen-lei"]}
                       if self.found else None)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Neo4j:
    def __init__(self, session):
        self._session = session

    def session(self):
        return self._session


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


def test_the_endpoint_serves_the_section(api):
    stats = _Stats()
    resp = api(_Session(), stats).get("/companies/ipsen/capital")
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "IPSEN"
    assert body["share_counts"][0]["shares"] == 83_814_526
    assert len(body["owners_tables"]) == 2
    assert stats.calls[0][1]["gids"] == ["ipsen", "ipsen-lei"]
    assert any("Info-financière" in s["name"] for s in body["sources"])


def test_a_company_without_filings_has_no_sources(api):
    body = api(_Session(), _Stats(empty=True)).get("/companies/ipsen/capital").json()
    assert body["share_counts"] == []
    assert body["sources"] == []
    assert api(_Session(), None).get("/companies/ipsen/capital").json()["sources"] == []


def test_an_unknown_company_is_404(api):
    assert api(_Session(found=False)).get("/companies/ipsen/capital").status_code == 404


def test_answers_are_cached_per_company(api):
    session = _Session()
    client = api(session, _Stats())
    client.get("/companies/ipsen/capital")
    client.get("/companies/ipsen/capital")
    assert session.queries == 1
    assert router.PRODUCER == "load_info_financiere"
