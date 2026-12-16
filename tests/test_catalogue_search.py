"""The catalogue search: a subject finds the data that answers it, also where
no word of the question is in the data's own label.

The thesaurus here is a cut of src/data/eurovoc.json.gz as built from the
Publications Office on 2026-12-16 (concept numbers, labels in the languages
used, the links among them, the place mark), so the links tested are real ones.
"""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routers import catalogue_search as router_module
from src.catalogue_search.index import CatalogueIndex, dataset_entry, doc_entry, source_entry
from src.catalogue_search.service import CatalogueSearch
from src.catalogue_search.thesaurus import Thesaurus, words

EUROVOC = {
    "4728": {"l": {"en": ["violence"], "pt": ["violência"]}, "nt": ["6557"],
             "rt": ["4727", "3943"]},
    "3943": {"l": {"en": ["crime against individuals"]}, "nt": ["1251", "5572"], "rt": ["4728"]},
    "1251": {"l": {"en": ["homicide", "assassination", "lawful killing", "manslaughter", "murder",
                          "unlawful killing"]}, "bt": ["3943"]},
    "5572": {"l": {"en": ["sexual offence", "sexual crime"]}, "bt": ["3943"], "nt": ["4727"]},
    "4727": {"l": {"en": ["sexual violence", "rape", "sexual abuse", "sexual assault"]},
             "bt": ["5572"], "rt": ["4728", "6557"]},
    "6557": {"l": {"en": ["domestic violence", "family violence", "marital violence",
                          "violence against a partner"]}, "bt": ["4728"], "rt": ["4727"]},
    "2243": {"l": {"en": ["European Parliament", "EP", "European Parliamentary Assembly",
                          "European Assembly"]}, "nt": ["2248"]},
    "2248": {"l": {"en": ["Member of the European Parliament"]}, "bt": ["2243"]},
    "4454": {"l": {"en": ["tea"], "da": ["te", "the"]}},
    "863": {"l": {"en": ["Spain", "Kingdom of Spain"], "es": ["España", "Reino de España"]},
            "geo": True},
    "1421": {"l": {"en": ["inflation", "fight against inflation", "rate of inflation",
                          "stagflation"],
                   "es": ["inflación", "estanflación", "lucha contra la inflación",
                          "tasa de inflación"]}},
}

OFFENCES = {
    "code": "crim_off_cat", "label": "Recorded offences by offence category", "theme": "crime",
    "notes": "reporting differs by country", "dim_ids": ["freq", "iccs", "unit", "geo", "time"],
    "nuts_levels": [0], "time_unit": "year",
    "dim_labels": {"iccs": {"ICCS0101": "Intentional homicide", "ICCS03011": "Rape",
                            "ICCS03012": "Sexual assault", "ICCS0502": "Theft"},
                   "unit": {"NR": "Number"},
                   "_dims": {"iccs": "International Classification of Crime"}},
}
HOUSES = {"code": "prc_hpi_a", "label": "House price index (annual)", "theme": "housing",
          "dim_ids": ["freq", "purchase", "unit", "geo", "time"],
          "dim_labels": {"purchase": {"DW_NEW": "Purchases of newly built dwellings"}}}
PARLIAMENT = {
    "producer": "load_eu_parliament", "label": "European Parliament debates and votes",
    "summary": "What is said in the European Parliament's plenary, and how each member votes.",
    "entities": ["Politician", "ParliamentVote"], "coverage": "Every sitting since July 2021."}
VICTIMS = {"code": "gbv_vtp_perp", "label": "Persons who experienced violence × perpetrator",
           "theme": "crime", "dim_ids": ["freq", "perp", "geo", "time"],
           "dim_labels": {"perp": {"PARTNER": "Partner", "NON_PARTNER": "Non-partner"}}}
PLACES = {"id": "store-places", "title": "Places and boundaries (OpenStreetMap, SQL)",
          "summary": "How to count and find places such as pharmacies.", "tags": ["osm"]}


@pytest.fixture
def index():
    entries = [dataset_entry(OFFENCES), dataset_entry(HOUSES), source_entry(PARLIAMENT),
               doc_entry(PLACES)]
    return CatalogueIndex(entries, Thesaurus(EUROVOC))


def _ids(found):
    return [r["id"] for r in found["results"]]


def test_violence_finds_the_offences_by_their_breakdowns(index):
    """No word of "violence" is in the table: EuroVoc's related "crime against
    individuals" and its narrower "rape" and "homicide" are."""
    found = index.search("violence")
    assert _ids(found)[0] == "crim_off_cat"
    labels = [b["label"] for b in found["results"][0]["breakdowns"]]
    assert {"Rape", "Intentional homicide"} <= set(labels)
    assert "Theft" not in labels
    assert found["about"] == ["violence"]


def test_a_question_in_portuguese_finds_the_same(index):
    assert _ids(index.search("violência contra as mulheres"))[0] == "crim_off_cat"


def test_members_of_parliament_find_the_parliament_through_the_broader_term(index):
    assert _ids(index.search("Members of the European Parliament"))[0] == "load_eu_parliament"


def test_a_function_word_is_never_a_concept():
    """"the" is tea in Danish; an English question is not about tea."""
    thesaurus = Thesaurus(EUROVOC)
    assert not thesaurus.named_in("the price of the house")


def test_fit_is_the_share_of_the_subject_an_entry_holds(index):
    """Homicides are held, inflation is not. A place says where to look, not what
    for; a word neither the catalogue nor EuroVoc knows cannot be judged."""
    top = index.search("homicide and inflation in Spain, as reported")["results"][0]
    assert top["id"] == "crim_off_cat"
    assert top["fit"] == 0.5
    assert top["missing"] == ["inflation"]


def test_a_subject_held_whole_fits_whole(index):
    top = index.search("precios de la vivienda en España: house prices")["results"][0]
    assert top["id"] == "prc_hpi_a"
    assert top["fit"] == 1.0
    assert "missing" not in top


def test_a_link_counts_less_than_the_word_itself():
    """Data on rape answers a question on violence in part; data that says
    violence answers it whole, and comes first."""
    index = CatalogueIndex([dataset_entry(OFFENCES), dataset_entry(VICTIMS)], Thesaurus(EUROVOC))
    results = index.search("violence")["results"]
    assert [r["id"] for r in results] == ["gbv_vtp_perp", "crim_off_cat"]
    assert results[0]["fit"] == 1.0
    assert 0 < results[1]["fit"] < 1
    assert "missing" not in results[1]


def test_part_of_a_concept_s_name_does_not_cover_it():
    """Data on violence lacks the "domestic" the question names with it."""
    index = CatalogueIndex([dataset_entry(VICTIMS)], Thesaurus(EUROVOC))
    top = index.search("domestic violence")["results"][0]
    assert top["missing"] == ["domestic"]
    assert top["fit"] == 0.5


def test_a_data_set_says_how_to_query_it(index):
    result = index.search("rape")["results"][0]
    assert result["how"]["dataset_code"] == "crim_off_cat"
    assert result["breakdowns"][0] == {"dimension": "iccs", "code": "ICCS03011", "label": "Rape"}
    assert "dimensions @> '{\"iccs\": \"ICCS03011\"}'" in result["how"]["example"]
    assert "also fix: freq, unit" in result["how"]["example"]


def test_plain_words_and_plurals_match(index):
    assert _ids(index.search("house prices"))[0] == "prc_hpi_a"
    assert words("Offences prices policies") == ["offence", "price", "policy"]


def test_meaning_finds_what_no_word_does(index):
    """With an embedder, an entry no word matched still comes back, below those
    the words found."""
    def embed(texts):
        return [[1.0, 0.0] if ("plac" in t.lower() or "chemist" in t.lower()) else [0.0, 1.0]
                for t in texts]
    meaning = CatalogueIndex(index.entries, Thesaurus(EUROVOC), embed)
    meaning.warm()
    assert _ids(meaning.search("where is the nearest chemist"))[0] == "store-places"


def test_an_embedder_that_fails_leaves_the_words(index):
    def broken(_texts):
        raise OSError("down")
    words_only = CatalogueIndex(index.entries, Thesaurus(EUROVOC), broken)
    words_only.warm()
    assert _ids(words_only.search("violence"))[0] == "crim_off_cat"


def test_the_endpoint_is_an_agent_tool_and_reads_the_statistics():
    app = FastAPI()
    app.include_router(router_module.router)
    stats = MagicMock(configured=True)
    stats.list_datasets.return_value = [OFFENCES, HOUSES]
    app.state.catalogue_search = CatalogueSearch(stats)
    client = TestClient(app)
    body = client.get("/catalogue/search", params={"q": "homicide", "limit": 3}).json()
    assert body["results"][0]["id"] == "crim_off_cat"
    assert client.get("/catalogue/search", params={"q": "x"}).status_code == 422
    marked = app.openapi()["paths"]["/catalogue/search"]["get"]["x-agent-tool"]
    assert marked["name"] == "find_data"


def test_a_data_set_is_described_as_the_code_has_it():
    """The store's copy of a description waits for the next sync; the search
    reads the code's, so the price index is found by "inflation" at once."""
    app = FastAPI()
    app.include_router(router_module.router)
    stats = MagicMock(configured=True)
    stats.list_datasets.return_value = [
        {"code": "prc_hicp_aind", "label": "HICP: annual average index and rate of change",
         "theme": "prices", "notes": None, "dim_ids": ["freq", "unit", "coicop", "geo", "time"],
         "dim_labels": {"coicop": {"CP00": "All-items HICP"}}}]
    app.state.catalogue_search = CatalogueSearch(stats)
    top = TestClient(app).get("/catalogue/search", params={"q": "inflation"}).json()["results"][0]
    assert top["id"] == "prc_hicp_aind"
    assert top["fit"] == 1.0


def test_wikidata_is_found_for_context_and_carries_its_warning():
    """When something happened is in the Wikidata mirror: find_data names it,
    with its language and the warning that it is community-edited and not for
    figures."""
    app = FastAPI()
    app.include_router(router_module.router)
    stats = MagicMock(configured=True)
    stats.list_datasets.return_value = [OFFENCES, HOUSES]
    app.state.catalogue_search = CatalogueSearch(stats)
    found = TestClient(app).get("/catalogue/search",
                                params={"q": "When was the Global Gateway launched"}).json()
    top = found["results"][0]
    assert top["id"] == "wikidata"
    assert top["how"]["lang"] == "sparql"
    assert top["how"]["caution"].startswith("Community-edited data: use it for context")
    assert "never for a figure" in top["how"]["caution"]
