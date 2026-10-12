"""GET /cohesion-grants/{disclosure_id}, and the disclosure_id on company
grant rows that links to it.

The row below is shaped the way the shared graph answered on 2026-10-12
for Q7447902 (Asenovgrad air quality, ERDF).
"""
# `_neo4j` is the attribute the contracts source mounts; swapping its
# session is how these tests script the graph's answer.
# pylint: disable=missing-function-docstring,protected-access,redefined-outer-name
from unittest.mock import MagicMock

import pytest

from src.data.graph.graph_contract_source import (
    UNNAMED_BENEFICIARY_NAMES,
    GraphContractSource,
)
from tests.dishka_fixtures import cleanup_dishka, make_test_client

ASENOVGRAD = {
    "disclosure_id": "Q7447902",
    "title": "Verbesserung der Luftqualität in der Gemeinde Asenovgrad",
    "title_published": "Improvement of air quality in the municipality of Asenovgrad",
    "title_lang": None,
    "description": "The overall goal of the project is to improve the air quality ...",
    "eu_contribution": 11899055.13,
    "total_budget": 13998888.39,
    "fund": "European Regional Development Fund",
    "programme": "Environment - BG - ERDF/CF",
    "start_date": "2024-03-13",
    "end_date": "2029-03-13",
    "nuts": "BG421",
    "country": "BGR",
    "year": 2024,
    "beneficiary_qid": "Q3883853",
    "beneficiaries": [{"gmr_id": "048aa257-77af-520e-8b2b-0dfd27fcbae6",
                       "name": "ОБЩИНА АСЕНОВГРАД", "country": "BGR"}],
}


def _source(session):
    src = GraphContractSource(MagicMock())
    src._neo4j.session.return_value.__enter__ = MagicMock(return_value=session)
    src._neo4j.session.return_value.__exit__ = MagicMock(return_value=False)
    return src


def _grant(row, lang=None, disclosure_id="Q7447902"):
    session = MagicMock()
    session.run.return_value.single.return_value = row
    return _source(session).get_cohesion_grant(disclosure_id, lang=lang), session


# ── the source ────────────────────────────────────────────────────────

def test_grant_is_read_in_the_language_with_the_original_beside_it():
    out, session = _grant(ASENOVGRAD, lang="de")
    assert out == {
        "disclosure_id": "Q7447902",
        "title": "Verbesserung der Luftqualität in der Gemeinde Asenovgrad",
        "title_original": "Improvement of air quality in the municipality of Asenovgrad",
        "title_lang": None,
        "description": "The overall goal of the project is to improve the air quality ...",
        "eu_contribution": 11899055.13,
        "total_budget": 13998888.39,
        "fund": "European Regional Development Fund",
        "programme": "Environment - BG - ERDF/CF",
        "start_date": "2024-03-13",
        "end_date": "2029-03-13",
        "nuts": "BG421",
        "country": "BGR",
        "year": 2024,
        "beneficiary_qid": "Q3883853",
        "kohesio_url": "https://kohesio.ec.europa.eu/de/projects/Q7447902",
        "beneficiaries": ASENOVGRAD["beneficiaries"],
    }
    cypher = session.run.call_args.args[0]
    assert "coalesce(d.title_de, d.title) AS title" in cypher


def test_grant_lookup_names_both_keys_of_the_composite_index():
    # :Disclosure(system, disclosure_id) is a composite range index: only an
    # equality on BOTH keeps the read an index seek (24 db hits on the
    # shared graph) instead of a label scan over every disclosure.
    _, session = _grant(ASENOVGRAD)
    cypher = session.run.call_args.args[0]
    assert "(d:Disclosure {system: 'eu-cohesion', disclosure_id: $did})" in cypher
    assert session.run.call_args.kwargs["did"] == "Q7447902"


def test_unnamed_beneficiaries_are_left_out():
    _, session = _grant(ASENOVGRAD)
    cypher = session.run.call_args.args[0]
    assert "OPTIONAL MATCH (d)-[:FILED_BY]->(c:Company)" in cypher
    assert "NOT toLower(trim(coalesce(c.name, ''))) IN $unnamed" in cypher
    assert session.run.call_args.kwargs["unnamed"] == list(UNNAMED_BENEFICIARY_NAMES)
    assert {"nan", ""} <= set(UNNAMED_BENEFICIARY_NAMES)


def test_untranslated_title_has_no_original():
    row = {**ASENOVGRAD, "title": ASENOVGRAD["title_published"]}
    out, _ = _grant(row, lang="en")
    assert out["title"] == "Improvement of air quality in the municipality of Asenovgrad"
    # title_en is written equal to the title on many English grants; the
    # same text twice is not an original.
    assert out["title_original"] is None


def test_kohesio_link_defaults_to_english_and_needs_a_qid():
    out, _ = _grant(ASENOVGRAD)
    assert out["kohesio_url"] == "https://kohesio.ec.europa.eu/en/projects/Q7447902"
    out, _ = _grant({**ASENOVGRAD, "disclosure_id": "not-a-qid"},
                    disclosure_id="not-a-qid")
    assert out["kohesio_url"] is None


def test_grant_without_named_beneficiaries_keeps_an_empty_list():
    out, _ = _grant({**ASENOVGRAD, "beneficiaries": []})
    assert out["beneficiaries"] == []


def test_unknown_grant_is_none():
    out, _ = _grant(None, disclosure_id="Q0")
    assert out is None


# ── company grant rows ────────────────────────────────────────────────

def test_company_grant_rows_carry_their_disclosure_id():
    session = MagicMock()
    session.run.return_value.single.return_value = {
        "name": "ОБЩИНА АСЕНОВГРАД", "country": "BGR", "grant_count": 1,
        "total_eu": 11899055.13}
    session.run.return_value.data.return_value = [
        {"disclosure_id": "Q7447902", "title": ASENOVGRAD["title_published"]}]
    out = _source(session).get_company_cohesion_grants("048aa257")
    assert out["grants"][0]["disclosure_id"] == "Q7447902"
    grants_cypher = session.run.call_args_list[1].args[0]
    assert "RETURN d.disclosure_id AS disclosure_id," in grants_cypher


# ── the route ─────────────────────────────────────────────────────────

@pytest.fixture
def client_with():
    def _make(source):
        return make_test_client(contract_source=source)
    yield _make
    cleanup_dishka()


def test_route_returns_the_grant_in_a_whitelisted_language(client_with):
    source = MagicMock()
    source.get_cohesion_grant.return_value = {"disclosure_id": "Q7447902",
                                              "beneficiaries": []}
    client = client_with(source)
    r = client.get("/cohesion-grants/Q7447902?lang=de-AT")
    assert r.status_code == 200
    assert r.json() == {"disclosure_id": "Q7447902", "beneficiaries": []}
    client.get("/cohesion-grants/Q7447902?lang=xx")
    asked = [(c.args[0], c.kwargs["lang"]) for c in source.get_cohesion_grant.call_args_list]
    assert asked == [("Q7447902", "de"), ("Q7447902", None)]


def test_route_404s_on_an_unknown_grant(client_with):
    source = MagicMock()
    source.get_cohesion_grant.return_value = None
    r = client_with(source).get("/cohesion-grants/Q0")
    assert r.status_code == 404
    assert r.json()["detail"] == "Cohesion grant not found"


def test_company_grants_route_passes_the_disclosure_id_through(client_with):
    source = MagicMock()
    source.get_company_cohesion_grants.return_value = {
        "gmr_id": "g1", "grants": [{"disclosure_id": "Q7447902", "title": "X"}],
        "grant_count": 1, "total_eu_contribution": 1.0}
    r = client_with(source).get("/companies/g1/cohesion-grants")
    assert r.status_code == 200
    assert r.json()["grants"][0]["disclosure_id"] == "Q7447902"
