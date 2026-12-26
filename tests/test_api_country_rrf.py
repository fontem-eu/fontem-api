"""Tests for /countries/{code}/rrf-recipients: a member state's largest
Recovery Fund recipients, read as whole identity classes."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,protected-access,redefined-outer-name

import pytest

from src.api.routers import countries as c
from src.api.routers import country_rrf as rrf
from src.api.app import app
from tests.dishka_fixtures import cleanup_dishka, make_test_client


def _row(name, eur, **kw):
    row = {"disclosure_id": f"LVA:{name}", "eur": eur, "snapshot_date": "2026-11-22",
           "plan_total_eur": 1000.0, "plan_recipients": 3, "gmr_id": f"g-{name}",
           "name": name, "authority_id": None, "ted_awards_won": 0, "ted_notices": 0,
           "cohesion": 0}
    row.update(kw)
    return row


ROWS = [
    _row("Satiksmes ministrija", 600.0, authority_id="a-1", ted_notices=4, cohesion=2),
    _row("Latvijas Banka", 300.0, ted_awards_won=7),
    _row("SIA Small", 100.0),
]


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def data(self):
        return list(self._rows)


class _Session:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.codes = []

    def run(self, _query, **params):
        self.codes.append(params["code"])
        return _Result(self.rows)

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


def test_recipients_are_ranked_with_their_share_of_the_listed_total():
    out = rrf.summarise("LVA", ROWS)
    assert [r["rank"] for r in out["recipients"]] == [1, 2, 3]
    assert out["total_eur"] == 1000.0
    assert [r["share"] for r in out["recipients"]] == [0.6, 0.3, 0.1]
    assert out["snapshot_date"] == "2026-11-22"
    assert out["plan_total_eur"] == 1000.0


def test_only_the_newest_export_is_listed():
    # The loader never retires a recipient that fell out of a later top 100:
    # it keeps its older snapshot date. Listing it inflated Latvia to 113
    # rows and its total past the export's own (2026-12-04).
    rows = [*ROWS, _row("SIA Gone", 900.0, snapshot_date="2026-05-01")]
    out = rrf.summarise("LVA", rows)
    assert [r["name"] for r in out["recipients"]] == [
        "Satiksmes ministrija", "Latvijas Banka", "SIA Small"]
    assert out["total_eur"] == 1000.0 == out["plan_total_eur"]
    assert out["snapshot_date"] == "2026-11-22"


def test_a_disclosure_filed_by_two_companies_is_listed_once():
    # A body renamed between exports ("Iekšlietu ministrijas Informācijas
    # centrs" -> "Iekšlietu digitālais centrs") can be FILED_BY both nodes.
    twin = {**ROWS[0], "gmr_id": "g-other", "name": "Old name"}
    out = rrf.summarise("LVA", [ROWS[0], twin, *ROWS[1:]])
    assert out["recipients_count"] == 3
    assert out["recipients"][0]["gmr_id"] == "g-Satiksmes ministrija"
    assert out["total_eur"] == 1000.0


def test_a_recipient_whose_class_holds_an_authority_is_a_public_body():
    out = rrf.summarise("LVA", ROWS)
    assert out["public_bodies"] == {"recipients": 1, "eur": 600.0}
    assert out["ted_buyers"] == {"recipients": 1, "eur": 600.0}
    assert out["ted_winners"] == {"recipients": 1, "eur": 300.0}
    assert out["cohesion"] == {"recipients": 1, "eur": 600.0}
    first = out["recipients"][0]
    assert first["authority_id"] == "a-1"
    assert first["ted_notices"] == 4


def test_the_headline_share_is_the_ten_largest_or_fewer():
    out = rrf.summarise("LVA", ROWS)
    assert out["top_share"] == {"recipients": 3, "share": 1.0}
    many = [_row(f"R{i}", 10.0) for i in range(20)]
    assert rrf.summarise("LVA", many)["top_share"] == {"recipients": 10, "share": 0.5}


def test_the_sources_are_the_ones_the_loaders_declare():
    urls = [s["url"] for s in rrf.sources()]
    assert any("recovery-and-resilience-scoreboard" in u for u in urls)
    assert "https://ted.europa.eu/" in urls


def test_the_endpoint_answers_for_a_member_state(api):
    session = _Session(ROWS)
    resp = api(session).get("/countries/lva/rrf-recipients")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == "LVA"
    assert body["iso2"] == "LV"
    assert session.codes == ["LVA"]
    assert body["recipients_count"] == 3
    assert body["sources"]


def test_a_member_state_with_nothing_loaded_is_404(api):
    assert api(_Session()).get("/countries/MLT/rrf-recipients").status_code == 404


def test_a_country_outside_the_union_is_404_without_a_query(api):
    session = _Session(ROWS)
    assert api(session).get("/countries/NOR/rrf-recipients").status_code == 404
    assert not session.codes


def test_the_code_must_be_alpha_3(api):
    assert api(_Session(ROWS)).get("/countries/L1/rrf-recipients").status_code == 422


def test_the_route_is_an_agent_tool():
    op = app.openapi()["paths"]["/countries/{code}/rrf-recipients"]["get"]
    assert op["x-agent-tool"]["name"] == "country_rrf_recipients"
