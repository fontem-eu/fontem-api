"""People national registers name (Zucman Z2, the owner's decision of
2026-11-25): the person API and the graph source behind it."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import pytest

from src.analysis.person_data_source import PersonDataSource
from src.data.graph.graph_person_source import GraphPersonSource
from tests.dishka_fixtures import cleanup_dishka, make_test_client

MARTINS = {"gmr_id": "p-1", "name": "Mārtiņš Balodis", "first_name": "Mārtiņš",
           "last_name": "Balodis", "nationality": "LVA", "country": "LVA",
           "source_dataset": "lv_business_register"}
ROLES = [
    {"kind": "director", "gmr_id": "c-1", "company_name": "SIA Rīgas Koki", "country": "LVA",
     "role": "BOARD_MEMBER", "start_date": "2016-01-21", "end_date": None, "current": True},
    {"kind": "owner", "gmr_id": "c-1", "company_name": "SIA Rīgas Koki", "country": "LVA",
     "shares_count": 600.0, "shares_currency": "EUR", "start_date": "2019-05-02",
     "end_date": None, "current": True},
]


class FakePeople(PersonDataSource):
    def __init__(self):
        self.searched = []

    def get_company_directors(self, gmr_id, include_former=False):
        return []

    def get_person(self, gmr_id):
        return dict(MARTINS) if gmr_id == "p-1" else None

    def get_person_roles(self, person_id):
        return list(ROLES) if person_id == "p-1" else []

    def search_persons(self, name, limit=10):
        self.searched.append((name, limit))
        return [{"person_id": "p-1", "name": "Mārtiņš Balodis", "company_count": 1}]


@pytest.fixture
def client():
    people = FakePeople()
    yield make_test_client(person_source=people), people
    cleanup_dishka()


def test_a_person_with_their_board_seats_and_shareholdings(client):
    http, _ = client
    body = http.get("/persons/p-1").json()
    assert body["person"]["name"] == "Mārtiņš Balodis"
    assert [r["kind"] for r in body["roles"]] == ["director", "owner"]
    assert body["roles"][1]["shares_count"] == 600.0


def test_an_unknown_person_is_404(client):
    http, _ = client
    assert http.get("/persons/nobody").status_code == 404


def test_a_person_search_asks_the_source(client):
    http, people = client
    body = http.get("/persons/search", params={"q": "Balodis", "limit": 5}).json()
    assert body["results"][0]["person_id"] == "p-1"
    assert people.searched == [("Balodis", 5)]


# ── the graph source ─────────────────────────────────────────────────


class _Recorder:
    """A Neo4jClient stand-in that records every query and returns rows."""

    def __init__(self, rows=None, single=None):
        self.queries, self.rows, self.row = [], rows or [], single

    def session(self):
        recorder = self

        class _S:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def run(self, query, **params):
                recorder.queries.append((query, params))

                class _R:
                    def data(self):
                        return list(recorder.rows)

                    def single(self):
                        return recorder.row
                return _R()
        return _S()


def test_directors_are_people_by_gmr_id_with_the_registers_dates():
    neo4j = _Recorder()
    GraphPersonSource(neo4j).get_company_directors("c-1")
    query, params = neo4j.queries[0]
    assert "p.gmr_id AS person_id" in query
    assert "r.valid_from AS start_date" in query
    assert params["gid"] == "c-1"


def test_a_person_is_read_by_gmr_id_without_their_identifiers():
    neo4j = _Recorder(single={"p": {**MARTINS, "id_number": "270389-*****",
                                    "birth_date": "1989-03", "name_clean": "martinsbalodis"}})
    person = GraphPersonSource(neo4j).get_person("p-1")
    assert person["name"] == "Mārtiņš Balodis"
    assert "id_number" not in person
    assert "birth_date" not in person
    assert "name_clean" not in person


def test_an_absent_person_is_none():
    assert GraphPersonSource(_Recorder(single=None)).get_person("x") is None


def test_roles_cover_board_seats_and_shareholdings():
    neo4j = _Recorder()
    GraphPersonSource(neo4j).get_person_roles("p-1")
    query, params = neo4j.queries[0]
    assert "DIRECTS" in query
    assert "OWNS" in query
    assert params["pid"] == "p-1"
    # AMF's declared stakes in the canonical vocabulary, a register's in its own
    for field in ("coalesce(r.pct_capital, r.percentage) AS pct_capital", "AS pct_votes",
                  "coalesce(r.shares, r.shares_count) AS shares", "AS as_of"):
        assert field in query


def test_a_name_search_seeks_the_index():
    """Millions of register people: a CONTAINS over every :Person would scan
    them all; the name_clean prefix is index-backed."""
    neo4j = _Recorder()
    GraphPersonSource(neo4j).search_persons("Mārtiņš Bal", limit=5)
    query, params = neo4j.queries[0]
    assert "name_clean STARTS WITH" in query
    assert "CONTAINS" not in query
    assert params["q"] == "Mārtiņš Bal"
    assert params["limit"] == 5
