"""A company's EU Transparency Register entries: the reader and the endpoint."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

import pytest

from src.api.routers import company_lobbying as router
from src.api.routers import countries as c
from src.data.graph import company_lobbying as cl
from tests.dishka_fixtures import cleanup_dishka, make_test_client

GOALS = ("Opella is the self-care challenger with the purest and third-largest portfolio "
         "in the Over-The-Counter (OTC) market globally.")

#: A real registrant (prod, 2026-12-26), trimmed to what the section reads.
OPELLA = {
    "disclosure_id": "2269134103674-43",
    "system": "eu-lobbying",
    "detail_name": "Opella Healthcare Group SAS",
    "detail_category": "Companies & groups",
    "detail_entity_form": "SAS, société par actions simplifiée",
    "detail_interest_represented": ("Promotes their own interests or the collective "
                                    "interests of their members"),
    "detail_country": "FRANCE",
    "detail_country_iso": "FRA",
    "detail_city": "Neuilly-sur-Seine",
    "detail_registration_date": "2026-03-20",
    "detail_active": True,
    "detail_cost_min": 100000,
    "detail_cost_max": 199999,
    "detail_members_fte": 0.45,
    "detail_persons_involved": 3,
    "detail_ep_passes": 0,
    "detail_interests": ["Public health", "Single market"],
    "detail_levels_of_interest": ["national", "european"],
    "detail_website": "https://www.opella.com",
    "detail_goals": GOALS,
    "detail_goals_lang": "en",
    "detail_goals_translated_from": GOALS,
    "detail_goals_fr": "Opella est le challenger de l'automédication.",
    "detail_goals_summarized_from": GOALS,
    "detail_goals_summary_en": "Opella lobbies for making self-care simple and accessible.",
    "detail_goals_summary_fr": "Opella fait pression pour des soins personnels simples.",
    "detail_client_names": ["never shown on the company page"],
}
EHDS = {"celex": "32025R0327", "title": "Règlement (UE) 2025/327 relatif à l’espace européen "
        "des données de santé", "doc_type": "Regulation", "date": "2025-02-11",
        "in_force": "true"}
MEDICINES = {"process_id": "2025-0102", "label": "2025/0102(COD)", "stage": "RDG1",
             "title_en": "Laying a framework for the security of supply of critical medicinal "
                         "products",
             "title_lang": "Établissement d’un cadre pour l’approvisionnement en médicaments "
                           "critiques"}


def _row(lobbyist, via, acts=(), procedures=(), **totals):
    """A registrations row; ``act_total`` larger than the acts listed, if given."""
    return {"lobbyist": lobbyist, "via": list(via), "acts": list(acts),
            "act_total": totals.get("act_total", len(acts)),
            "procedures": list(procedures), "procedure_total": len(procedures)}


class _Result(list):
    def single(self):
        return self[0] if self else None


class _Session:
    """Answers the class read, then the registrations read."""

    def __init__(self, rows=(), found=True):
        self.rows, self.found, self.calls = list(rows), found, []

    def run(self, query, **params):
        self.calls.append((query, params))
        if "apoc.path.subgraphNodes" in query:
            assert params == {"gid": "opella"}
            return _Result([{"name": "OPELLA HEALTHCARE GROUP SAS", "ids": ["e:1", "e:2"],
                             "gids": ["opella", "opella-lei"]}] if self.found else [])
        assert query == cl.REGISTRATIONS
        return _Result(self.rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ── the reader ────────────────────────────────────────────────────

def test_registrations_are_read_over_every_record_of_the_company():
    session = _Session([_row(OPELLA, ["opella"])])
    cl.company_lobbying(session, "opella", "fr")
    _, params = session.calls[1]
    assert params == {"ids": ["e:1", "e:2"], "lang": "fr", "limit": cl.FOLLOWS_LIMIT}


def test_the_read_names_the_register_and_caps_what_each_entry_follows():
    assert "(l:Lobbyist {system: 'eu-lobbying'})-[:FILED_BY]->(m)" in cl.REGISTRATIONS
    assert "elementId(m) IN $ids" in cl.REGISTRATIONS
    assert "acts[..$limit]" in cl.REGISTRATIONS
    assert "procedures[..$limit]" in cl.REGISTRATIONS
    assert "size(acts) AS act_total" in cl.REGISTRATIONS


def test_an_entry_two_records_filed_is_listed_once_as_filed_by_both():
    out = cl.company_lobbying(_Session([_row(OPELLA, ["opella"]),
                                        _row(dict(OPELLA), ["opella-lei", "opella"])]),
                              "opella")
    assert len(out["entries"]) == 1
    assert out["entries"][0]["filed_by"] == ["opella", "opella-lei"]


def test_procedures_read_in_the_language_asked_with_their_file():
    entry = cl.company_lobbying(_Session([_row(OPELLA, ["opella"], [EHDS], [MEDICINES])]),
                                "opella", "fr")["entries"][0]
    assert entry["legal_acts"] == {"total": 1, "items": [EHDS]}
    assert entry["procedures"]["items"] == [{
        "process_id": "2025-0102", "label": "2025/0102(COD)", "stage": "RDG1",
        "title": MEDICINES["title_lang"],
        "url": ("https://oeil.europarl.europa.eu/oeil/fr/procedure-file"
                "?reference=2025/0102(COD)")}]
    english = cl._procedure(MEDICINES, None)
    assert english["title"] == MEDICINES["title_en"]


def test_a_company_without_an_entry_has_none_and_an_unknown_one_is_none():
    assert cl.company_lobbying(_Session([]), "opella") == {
        "name": "OPELLA HEALTHCARE GROUP SAS", "entries": []}
    assert cl.company_lobbying(_Session(found=False), "opella") is None


# ── the endpoint ──────────────────────────────────────────────────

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

    def make(session):
        client = make_test_client(neo4j_client=_Neo4j(session))
        made.append(client)
        return client
    yield make
    cleanup_dishka()


def test_the_endpoint_serves_each_registration_in_the_readers_language(api):
    session = _Session([_row(OPELLA, ["opella"], [EHDS], [MEDICINES], act_total=21)])
    resp = api(session).get("/companies/opella/lobbying?lang=fr")
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "OPELLA HEALTHCARE GROUP SAS"
    (reg,) = body["registrations"]
    assert reg["disclosure_id"] == "2269134103674-43"
    assert reg["name"] == "Opella Healthcare Group SAS"
    assert reg["category"] == "Companies & groups"
    assert reg["country_code"] == "FR"
    assert reg["declared_spend"] == {"min_eur": 100000, "max_eur": 199999, "currency": "EUR"}
    assert reg["goals"] == OPELLA["detail_goals_fr"]
    assert reg["goals_translated"] is True
    assert reg["goals_original"] == GOALS
    assert reg["goals_summary"] == OPELLA["detail_goals_summary_fr"]
    assert reg["goals_summary_lang"] == "fr"
    assert reg["interests"] == ["Public health", "Single market"]
    assert reg["page"] == "/lobbyist/2269134103674-43"
    assert reg["register_url"].endswith("?id=2269134103674-43")
    assert reg["filed_by"] == ["opella"]
    assert reg["follows"]["legal_acts"]["total"] == 21
    assert reg["follows"]["procedures"]["items"][0]["title"] == MEDICINES["title_lang"]
    assert "finances" not in reg
    assert any("Transparency Register" in s["name"] for s in body["sources"])


def test_a_company_without_an_entry_has_an_empty_list_and_no_sources(api):
    body = api(_Session([])).get("/companies/opella/lobbying").json()
    assert body["registrations"] == []
    assert body["sources"] == []


def test_an_unknown_company_is_404(api):
    assert api(_Session(found=False)).get("/companies/opella/lobbying").status_code == 404


def test_answers_are_cached_per_company_and_language(api):
    session = _Session([_row(OPELLA, ["opella"])])
    client = api(session)
    client.get("/companies/opella/lobbying?lang=fr")
    client.get("/companies/opella/lobbying?lang=fr")
    assert len(session.calls) == 2
    client.get("/companies/opella/lobbying?lang=de")
    assert len(session.calls) == 4


def test_the_assistant_can_call_it():
    op = make_test_client(neo4j_client=_Neo4j(_Session())).app.openapi()[
        "paths"]["/companies/{gmr_id}/lobbying"]["get"]
    cleanup_dishka()
    assert op["x-agent-tool"]["name"] == "company_lobbying"
    assert op["x-agent-tool"]["group"] == "companies"
    assert router.PRODUCER == "load_eu_lobbying"
