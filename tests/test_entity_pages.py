"""The one-page profiles' reads: a company's filings, listings and venues,
and the pages of a fund, a venue, a legal act and a sanctions entry."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,missing-class-docstring,redefined-outer-name,protected-access

import pytest

from src.api.routers import countries as c
from src.data.graph import entity_pages as pages
from tests.dishka_fixtures import cleanup_dishka, make_test_client

LVMH = {"name": "LVMH", "country": "FRA", "ids": ["e:1", "e:2"], "gids": ["lvmh", "lvmh-lei"]}
EURONEXT = {"kind": "company", "id": "euronext", "name": "EURONEXT PARIS SA", "country": "FRA"}


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def data(self):
        return list(self._rows)

    def single(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


class _Session:
    """Answers each query by a phrase only it contains; unknown phrases
    answer nothing, as an absent node does."""

    def __init__(self, answers):
        self.answers = answers
        self.queries = []

    def run(self, query, **params):
        key = next((k for k in self.answers if k in query), None)
        self.queries.append((key, params))
        return _Result(self.answers.get(key, []))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Neo4j:
    def __init__(self, session):
        self._session = session

    def session(self, **_config):
        return self._session


# ── filings ───────────────────────────────────────────────────────────

def _filings_session(found=True):
    return _Session({
        "apoc.path.subgraphNodes": [LVMH] if found else [],
        "AS label, count(*) AS count": [
            {"kind": "Inside Information", "label": "Inside Information", "count": 2},
            {"kind": "Annual financial and audit reports",
             "label": "Annual financial and audit reports", "count": 1}],
        "rows[$offset..$offset + $limit]": [{"total": 2, "rows": [
            {"id": "ACT/1", "date": "2026-01-29", "kind": "Inside Information",
             "title": "RESULTATS ANNUELS 2025", "url": "https://echanges.dila.gouv.fr/x.pdf"},
            {"id": "ACT/2", "date": "2025-07-24", "kind": "Inside Information",
             "title": "RESULTATS SEMESTRIELS", "url": "https://echanges.dila.gouv.fr/y.pdf"}]}],
    })


def test_filings_count_every_kind_and_page_the_one_asked():
    session = _filings_session()
    out = pages.company_filings(session, "lvmh", kind="Inside Information", lang="fr",
                                limit=10, offset=0)
    assert out["total"] == 3
    assert out["matching"] == 2
    assert [k["kind"] for k in out["kinds"]][0] == "Inside Information"
    assert out["items"][0]["date"] == "2026-01-29"
    page_params = next(p for k, p in session.queries if k == "rows[$offset..$offset + $limit]")
    assert page_params["ids"] == ["e:1", "e:2"]          # the twins are read as one
    assert page_params["kind"] == "Inside Information"
    assert page_params["lang"] == "fr"
    assert "NULL" in page_params["no_text"]               # DILA's missing English


def test_filings_of_an_unknown_company_are_none():
    assert pages.company_filings(_filings_session(found=False), "nobody") is None


# ── listings, venues operated, sanctions ──────────────────────────────

def test_two_records_of_one_listing_read_as_one():
    row = {"isin": "FR0000121014", "ticker": "MC", "mic": "XPAR", "venue": "EURONEXT PARIS"}
    session = _Session({
        "apoc.path.subgraphNodes": [LVMH],
        "MATCH (m)-[:LISTED_AS]->(l:Listing)": [{"total": 3, "rows": [
            row, dict(row), {**row, "mic": "XETR", "venue": "XETRA"}]}],
        "MATCH (v:Venue)-[:OPERATED_BY]->(m)": [],
        "MATCH (m)-[:SANCTIONED]-(s:SanctionedEntity)": [],
    })
    out = pages.company_market(session, "lvmh")
    assert [r["mic"] for r in out["listings"]["rows"]] == ["XPAR", "XETR"]
    assert out["listings"]["total"] == 3
    assert out["operated_venues"] == []
    assert out["sanctions"] == []


# ── venue, fund ───────────────────────────────────────────────────────

def test_a_venue_says_who_operates_it_and_lists_its_segments():
    session = _Session({
        "MATCH (v:Venue {mic: $mic})": [{
            "venue": {"mic": "XPAR", "name": "EURONEXT - EURONEXT PARIS", "level": "OPRT"},
            "operator": EURONEXT, "operating_venue": None, "listings": 31}],
        "MATCH (s:Venue {operating_mic: $mic})": [
            {"mic": "ALXP", "name": "EURONEXT GROWTH PARIS", "listings": 4}],
    })
    out = pages.venue_profile(session, "XPAR")
    assert out["operator"]["name"] == "EURONEXT PARIS SA"
    assert out["listings"] == 31
    assert out["segments"][0]["mic"] == "ALXP"


def test_an_unknown_venue_or_fund_is_none():
    assert pages.venue_profile(_Session({}), "ZZZZ") is None
    assert pages.fund_profile(_Session({}), "nobody") is None


def test_a_fund_carries_its_counts():
    session = _Session({"MATCH (f:InvestmentFund {gmr_id: $gid})": [{
        "fund": {"gmr_id": "f1", "name": "ISHARES III", "lei": "X" * 20},
        "regions": [{"code": "IE061", "name": "Dublin"}],
        "listings": 3111, "sub_funds": 12, "directors": 3}]})
    out = pages.fund_profile(session, "f1")
    assert out["name"] == "ISHARES III"
    assert out["counts"] == {"listings": 3111, "sub_funds": 12, "directors": 3}


# ── legal act ─────────────────────────────────────────────────────────

def _act_session():
    return _Session({
        "RETURN a {.celex": [{"act": {"celex": "32024R1689", "doc_type": "Regulation"},
                              "title": "Artificial Intelligence Act",
                              "title_en": "Artificial Intelligence Act"}],
        "type(r) AS rel": [
            {"rel": "AMENDS", "outgoing": True, "total": 2,
             "rows": [{"celex": "32018R1139"}, {"celex": "32019R2144"}]},
            {"rel": "AMENDS", "outgoing": False, "total": 1, "rows": [{"celex": "32025R0001"}]},
        ],
        "MATCH (p:LegislativeProcedure)-[:PRODUCED]->": [{
            "process_id": "2021-0106", "label": "2021/0106(COD)", "stage": "Completed",
            "procedure_type": "COD",
            "title_en": "Artificial Intelligence Act ***I", "title_lang": None,
            "vote_total": 1,
            "votes": [{"vote_id": 1, "date": "2024-03-13", "outcome": "ADOPTED",
                       "votes_for": 523, "title_en": "Artificial Intelligence Act ***I",
                       "title_lang": None}]}],
        "MATCH (l:Lobbyist)-[:FOLLOWS]->": [{"total": 183, "rows": [{"id": "l1"}]}],
        "MATCH (s:SanctionedEntity)-[:DESIGNATED_BY]->": [{"total": 0, "rows": []}],
    })


def test_an_act_names_each_relation_from_its_own_side():
    out = pages.legal_act(_act_session(), "32024R1689", "en")
    assert out["related"]["amends"]["total"] == 2
    assert out["related"]["amended_by"]["rows"] == [{"celex": "32025R0001"}]
    assert out["eurlex_url"].endswith("/EN/TXT/?uri=CELEX:32024R1689")


def test_an_acts_procedure_and_votes_read_as_titles():
    out = pages.legal_act(_act_session(), "32024R1689", "en")
    procedure = out["procedures"][0]
    assert procedure["title"] == "Artificial Intelligence Act"     # the ***I mark goes
    assert procedure["votes"][0]["title"] == "Artificial Intelligence Act"
    assert "title_en" not in procedure["votes"][0]
    assert out["lobbyists"]["total"] == 183
    assert out["sanctions"]["total"] == 0


def test_an_unknown_act_is_none():
    assert pages.legal_act(_Session({}), "32099R9999") is None


def test_eurlex_speaks_the_readers_language():
    assert "/DE/TXT/" in pages.eurlex_url("32016R0679", "de")
    assert "/EN/TXT/" in pages.eurlex_url("32016R0679", None)


# ── sanctions entry ───────────────────────────────────────────────────

def test_a_sanctions_entry_carries_its_acts_and_matches():
    session = _Session({"MATCH (s:SanctionedEntity {entity_id: $id})": [{
        "entry": {"entity_id": "s1", "name": "Rosbank", "subject_type": "entity"},
        "acts": [{"celex": "32014R0269"}], "regimes": [{"regime_id": 28}],
        "countries": [{"code": "RUS", "name": "Russia"}],
        "matched": [{"kind": "company", "id": "rosbank", "name": "ROSBANK"}]}]})
    out = pages.sanction_entry(session, "s1", "en")
    assert out["name"] == "Rosbank"
    assert out["matched"][0]["id"] == "rosbank"
    assert out["acts"][0]["celex"] == "32014R0269"
    assert pages.sanction_entry(_Session({}), "nobody") is None


# ── the endpoints ─────────────────────────────────────────────────────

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


def test_the_filings_endpoint_serves_a_page(api):
    resp = api(_filings_session()).get("/companies/lvmh/filings?limit=2&lang=en")
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 3
    assert len(body["items"]) == 2
    assert body["source"]["url"].startswith("https://www.info-financiere.gouv.fr")


def test_unknown_entities_are_404(api):
    client = api(_Session({}))
    assert client.get("/companies/nobody/filings").status_code == 404
    assert client.get("/companies/nobody/market").status_code == 404
    assert client.get("/funds/nobody").status_code == 404
    assert client.get("/venues/ZZZZ").status_code == 404
    assert client.get("/legal-acts/32099R9999").status_code == 404
    assert client.get("/sanctions/nobody").status_code == 404


def test_malformed_keys_are_404_without_a_query(api):
    session = _Session({})
    client = api(session)
    assert client.get("/venues/not-a-mic").status_code == 404
    assert client.get("/legal-acts/DROP TABLE").status_code == 404
    assert not session.queries


def test_a_mic_is_read_in_upper_case(api):
    session = _Session({"MATCH (v:Venue {mic: $mic})": [{
        "venue": {"mic": "XPAR"}, "operator": None, "operating_venue": None, "listings": 0}]})
    resp = api(session).get("/venues/xpar")
    assert resp.status_code == 200
    assert resp.json()["mic"] == "XPAR"
    assert session.queries[0][1]["mic"] == "XPAR"
