"""A country's public contracts: the nightly profile and its endpoint."""
# pylint: disable=redefined-outer-name,protected-access
from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api.app import app
from src.api.routers import countries as countries_router
from src.api.routers import country_contracts as route
from src.etl import country_contracts as cc


def _row(year, published, contracts, eur, **kw):
    return {"year": year, "published": published, "contracts": contracts, "eur": eur,
            "source": kw.get("source"), "no_call": kw.get("no_call"),
            "framework": kw.get("framework", False)}


class _Graph:
    """The graph by query: what each returns, and what it was asked."""

    def __init__(self, monkeypatch, **answers):
        self.answers = answers
        self.asked = []
        monkeypatch.setattr(cc, "_read", self._read)

    def _read(self, _driver, query, **params):
        self.asked.append((query, params))
        name = {cc._BUYERS: "buyers", cc._YEARS: "years", cc._WINNERS: "winners",
                cc._RECOUNT: "recount", cc._NAMES["company"]: "companies",
                cc._NAMES["authority"]: "authorities"}[query]
        answer = self.answers.get(name, [])
        return answer(params) if callable(answer) else answer


class _Conn:
    """The rank tables: the top buyers and the clusters it knows."""

    def __init__(self, buyers=(), clusters=()):
        self.answers = {cc._TOP_BUYERS: list(buyers), cc._CLUSTERS: list(clusters)}

    def execute(self, query, _params):
        rows = self.answers[query]
        return type("Cur", (), {"fetchall": lambda _self: rows})()


def _names(params):
    return [{"id": i, "name": i.upper(), "country": "FRA"} for i in params["ids"]]


def test_a_year_adds_up_by_where_the_contract_is_published(monkeypatch):
    _Graph(monkeypatch, buyers=[{"id": "a"}], years=[
        _row(2024, "ted", 2, 10.0, no_call=False),
        _row(2024, "both", 1, 5.0, no_call=True),
        _row(2024, "register", 4, 3.0, source="decp-fr", no_call=True),
        _row(2024, "register", 1, 100.0, source="decp-fr", framework=True),
    ], authorities=_names, companies=_names)
    found = cc.profile(_Conn(), None, "FRA")
    assert found["registers"] == ["decp-fr"]
    (year,) = found["years"]
    assert year == {
        "year": 2024,
        "ted": {"contracts": 2, "value_eur": 10.0},
        "both": {"contracts": 1, "value_eur": 5.0},
        "register": {"contracts": 5, "value_eur": 103.0},
        "no_call": {"contracts": 5, "value_eur": 8.0},
        # The framework's procedure is not stated: it is in no share.
        "call_known": {"contracts": 7, "value_eur": 18.0},
        "framework": {"contracts": 1, "value_eur": 100.0},
    }


def test_years_that_cannot_be_are_left_out(monkeypatch):
    _Graph(monkeypatch, buyers=[{"id": "a"}], years=[
        _row(None, "ted", 1, 1.0), _row(1008, "ted", 1, 1.0), _row(2999, "ted", 1, 1.0),
        _row(2020, "ted", 1, 1.0)])
    assert [y["year"] for y in cc.profile(_Conn(), None, "FRA")["years"]] == [2020]


def test_a_country_without_contracts_has_no_profile(monkeypatch):
    _Graph(monkeypatch, buyers=[{"id": "a"}])
    assert cc.profile(_Conn(), None, "MLT") is None


def test_buyers_are_read_a_page_at_a_time(monkeypatch):
    monkeypatch.setattr(cc, "BUYERS_PAGE", 2)
    graph = _Graph(monkeypatch, buyers=[{"id": i} for i in "abcde"],
                   years=lambda p: [_row(2020, "ted", len(p["ids"]), 0.0)])
    found = cc.profile(_Conn(), None, "FRA")
    assert found["buyers"] == 5
    assert found["years"][0]["ted"]["contracts"] == 5
    assert [p["ids"] for q, p in graph.asked if q == cc._YEARS] == [["a", "b"], ["c", "d"], ["e"]]


def test_the_records_of_one_supplier_are_one_and_counted_again(monkeypatch):
    """Veolia twice: each record won less than Suez, together they won more.
    The contract both records are on counts once, so the recount decides."""
    graph = _Graph(
        monkeypatch, buyers=[{"id": "a"}], years=[_row(2020, "ted", 1, 1.0)],
        winners=[{"id": "veolia1", "eur": 60.0}, {"id": "veolia2", "eur": 50.0},
                 {"id": "suez", "eur": 100.0}],
        recount=lambda p: [{"k": c["k"], "contracts": 3,
                            "eur": {"v": 105.0, "suez": 100.0}[c["k"]]} for c in p["clusters"]],
        companies=_names)
    conn = _Conn(clusters=[("veolia1", "veolia1", "v"), ("veolia1", "veolia3", "v"),
                           ("veolia2", "veolia1", "v"), ("suez", "suez", "suez")])
    found = cc.profile(conn, None, "FRA")
    assert [(s["id"], s["value_eur"]) for s in found["top_suppliers"]] == [
        ("veolia1", 105.0), ("suez", 100.0)]
    clusters = next(p["clusters"] for q, p in graph.asked if q == cc._RECOUNT)
    # A record that won nothing here still belongs to the company.
    assert {"k": "v", "ids": ["veolia1", "veolia2", "veolia3"]} in clusters


def test_the_largest_buyers_come_from_the_figures(monkeypatch):
    _Graph(monkeypatch, buyers=[{"id": "a"}], years=[_row(2020, "ted", 1, 1.0)],
           authorities=_names)
    found = cc.profile(_Conn(buyers=[("paris", 12, 9.5), ("lyon", 3, 4.0)]), None, "FRA")
    assert found["top_buyers"] == [
        {"id": "paris", "contracts": 12, "value_eur": 9.5, "name": "PARIS", "country": "FRA"},
        {"id": "lyon", "contracts": 3, "value_eur": 4.0, "name": "LYON", "country": "FRA"}]


def test_contracts_are_counted_by_the_shared_rules():
    for query in (cc._YEARS, cc._WINNERS):
        assert "ct.is_current = true" in query
        assert "ct.covered" in query
        assert "value_low_confidence" in query
        assert "b.authority_id < a.authority_id" in query  # two buyers, one contract


def test_the_procedure_says_whether_there_was_a_call():
    """Not the is_no_call flag: it marks TED's "other single-stage procedure"
    and is missing on France's adapted procedure, half of DECP."""
    assert "is_no_call" not in cc._YEARS
    rule = cc._NO_CALL
    assert rule in cc._YEARS
    cases = [line.split("THEN")[1].strip() for line in rule.splitlines() if "THEN" in line]
    assert cases == ["true", "null", "false", "false"]
    assert rule.index("'neg-wo-call'") < rule.index("'oth-'") < rule.index("IS NOT NULL")
    assert "procédure adaptée" in rule


# ── the endpoint ───────────────────────────────────────────────────────

STORED = {"code": "FRA", "registers": ["decp-fr"], "buyers": 2, "years": [],
          "top_buyers": [], "top_suppliers": [], "computed_at": "2026-12-13T02:10:00+00:00"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SEARCH_DATABASE_URL", "postgresql://x@localhost/x")
    monkeypatch.setattr(countries_router, "_cache", {})
    return TestClient(app)


def test_the_endpoint_names_the_register_it_rests_on(client, monkeypatch):
    monkeypatch.setattr(route, "_stored", lambda _dsn, code: {**STORED, "code": code})
    body = client.get("/countries/fra/contracts").json()
    assert body["code"] == "FRA"
    assert body["iso2"] == "FR"
    names = " ".join(s["name"] for s in body["sources"])
    assert "commande publique" in names
    assert "TED" in names
    assert "BASE" not in names


def test_no_profile_is_a_404_that_is_not_remembered(client, monkeypatch):
    def missing(_dsn, _code):
        raise HTTPException(status_code=404, detail="no public contracts known for this country")
    monkeypatch.setattr(route, "_stored", missing)
    assert client.get("/countries/USA/contracts").status_code == 404
    monkeypatch.setattr(route, "_stored", lambda _dsn, _code: STORED)
    assert client.get("/countries/USA/contracts").status_code == 200


def test_without_a_store_the_endpoint_says_so(client, monkeypatch):
    monkeypatch.delenv("SEARCH_DATABASE_URL")
    monkeypatch.delenv("EVENTS_DATABASE_URL", raising=False)
    assert client.get("/countries/FRA/contracts").status_code == 503


def test_the_route_is_an_agent_tool():
    op = app.openapi()["paths"]["/countries/{code}/contracts"]["get"]
    assert op["x-agent-tool"]["name"] == "country_public_contracts"
