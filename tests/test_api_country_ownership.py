"""Tests for /countries/{code}/ownership: company-to-company ownership into
a country, from national registers and GLEIF, with twins merged."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,protected-access,redefined-outer-name

import pytest

from src.api.app import app
from src.api.routers import countries as c
from src.api.routers import country_ownership as own
from tests.dishka_fixtures import cleanup_dishka, make_test_client


def _owner(gmr_id, name, owned, country="LVA", lei=None):
    return {"gmr_id": gmr_id, "name": name, "country": country, "lei": lei,
            "owned": [{"rep": rep, "vias": vias} for rep, vias in owned]}


def test_two_records_of_one_owner_are_one_group_and_count_a_company_once():
    """GLEIF knows the parent by its LEI, the register by its register
    number; the consolidator linked them. One group, and the subsidiary
    both name is one company, owned via both sources."""
    candidates = [
        _owner("g-reg", "SIA Latvenergo", [("c1", ["register"]), ("c2", ["register"])]),
        _owner("g-lei", "Latvenergo AS", [("c2", ["gleif"]), ("c3", ["gleif"])],
               lei="2138000NFY2GOR4ZVK03"),
        _owner("g-other", "SIA Other", [("c9", ["register"])]),
    ]
    classes = {"g-reg": {"members": ["g-lei", "g-reg"], "authority_id": None},
               "g-lei": {"members": ["g-lei", "g-reg"], "authority_id": None}}
    groups = own.merge_groups(candidates, classes)
    assert len(groups) == 2
    first = groups[0]
    assert first["name"] == "Latvenergo AS"          # the LEI record speaks for it
    assert first["gmr_id"] == "g-lei"
    assert first["lei"] == "2138000NFY2GOR4ZVK03"
    assert (first["owned"], first["register"], first["gleif"]) == (3, 2, 2)
    assert first["records"] == 2
    assert first["iso2"] == "LV"


def test_a_public_owner_carries_its_authority():
    candidates = [_owner("g-min", "Ekonomikas ministrija", [("c1", ["register"])])]
    classes = {"g-min": {"members": ["g-min"], "authority_id": "a-7"}}
    assert own.merge_groups(candidates, classes)[0]["authority_id"] == "a-7"


def test_an_owner_without_a_class_answer_stands_alone():
    groups = own.merge_groups([_owner("g-x", "X", [("c1", ["gleif"])], country=None)], {})
    assert groups[0]["records"] == 1
    assert groups[0]["country"] is None
    assert groups[0]["iso2"] is None


def test_sources_cite_gleif_then_each_register():
    refs = own.sources(["lv_business_register", "ee_ariregister"])
    urls = [r["url"] for r in refs]
    assert "gleif" in urls[0]
    assert "https://www.opensanctions.org/datasets/lv_business_register/" in urls
    # A register no loader describes yet still links to its page.
    assert refs[-1] == {"name": "ee_ariregister, via OpenSanctions",
                        "url": "https://www.opensanctions.org/datasets/ee_ariregister/"}


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def data(self):
        return list(self._rows)

    def single(self):
        return _Record(self._rows[0])


class _Record(dict):
    def data(self):
        return dict(self)


class _Session:
    """Answers each of the profile's queries by a phrase only it contains."""

    def __init__(self):
        self.answers = {
            "RETURN count(c) AS n": [{"n": 24328}],
            "AS unknown": [{"owned": 12658, "register": 12590, "gleif": 149,
                            "foreign": 91, "unknown": 4428}],
            "collect({rep: rep, vias: vias})": [
                _owner("g-1", "SIA Mintos Capital Management", [("c1", ["register"])])],
            "UNWIND $ids": [{"gid": "g-1", "members": ["g-1"], "authority_id": None}],
            "AS owners": [{"country": "EST", "owners": 14, "companies": 15}],
            "DIRECTOR_OF": [{"companies": 617, "directors": 826}],
            "AS shareholders": [{"companies_owned": 11800, "shareholders": 20500,
                                 "companies_directed": 12000, "board_members": 15900}],
            "source_dataset AS dataset": [
                {"dataset": "lv_business_register", "links": 15815, "companies": 12594}],
        }
        self.queries = []

    def run(self, query, **_params):
        key = next(k for k in self.answers if k in query)
        self.queries.append(key)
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


@pytest.fixture(autouse=True)
def _fresh_cache():
    c._cache.clear()
    yield
    c._cache.clear()


@pytest.fixture
def api():
    def make(session):
        return make_test_client(neo4j_client=_Neo4j(session))
    yield make
    cleanup_dishka()


def test_each_query_finds_its_answer():
    """The phrases the fake keys on are each in exactly one query."""
    queries = [own._COMPANIES, own._COVERAGE, own._CANDIDATES, own._CLASSES,
               own._FOREIGN, own._DIRECTORS, own._PEOPLE, own._REGISTERS]
    for phrase in _Session().answers:
        assert sum(phrase in q for q in queries) == 1, phrase


def test_the_endpoint_returns_the_profile(api):
    session = _Session()
    resp = api(session).get("/countries/lva/ownership")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == "LVA"
    assert body["companies"] == 24328
    assert body["owned"]["register"] == 12590
    assert body["owned"]["unknown"] == 4428
    assert body["directed"] == {"companies": 617, "directors": 826}
    assert body["people"] == {"companies_owned": 11800, "shareholders": 20500,
                              "companies_directed": 12000, "board_members": 15900}
    assert body["groups"][0]["name"] == "SIA Mintos Capital Management"
    assert body["foreign_parents"] == [{"country": "EST", "owners": 14, "companies": 15,
                                        "iso2": "EE"}]
    assert [r["dataset"] for r in body["registers"]] == ["lv_business_register"]
    assert len(body["sources"]) >= 2


def test_answers_are_cached_per_country(api):
    session = _Session()
    client = api(session)
    client.get("/countries/LVA/ownership")
    n = len(session.queries)
    client.get("/countries/LVA/ownership")
    assert len(session.queries) == n


def test_the_code_must_be_alpha_3(api):
    assert api(_Session()).get("/countries/L1/ownership").status_code == 422


def test_the_route_is_an_agent_tool():
    op = app.openapi()["paths"]["/countries/{code}/ownership"]["get"]
    assert op["x-agent-tool"]["name"] == "country_company_ownership"


def test_amf_is_named_as_a_declared_stake_source_not_a_register():
    out = own.sources(["amf-bdif"])
    assert {"name": "AMF, threshold-crossing notices (BDIF)",
            "url": "https://bdif.amf-france.org/"} in out
    assert not any("opensanctions.org/datasets/amf-bdif" in (s.get("url") or "") for s in out)
