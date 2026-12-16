"""The catalogue search: a subject finds the data that answers it, also where
no word of the question is in the data's own label.

The thesaurus here is a cut of EuroVoc as published (concept numbers and links
as on 2026-12-15), so the links tested are real ones.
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
    "4728": {"l": {"en": ["violence"], "pt": ["violência"]}, "rt": ["c_crime_ind"],
             "nt": ["1430"]},
    "1430": {"l": {"en": ["domestic violence", "family violence"]}, "bt": ["4728"]},
    "c_crime_ind": {"l": {"en": ["crime against individuals"]}, "nt": ["4727", "3567"]},
    "4727": {"l": {"en": ["sexual offence", "rape"]}},
    "3567": {"l": {"en": ["homicide"]}},
    "4734": {"l": {"en": ["European Parliament"]}},
    "2244": {"l": {"en": ["Member of the European Parliament", "MEP"]}, "bt": ["4734"]},
    "9999": {"l": {"en": ["tea"], "cs": ["the"]}},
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
    assert _ids(index.search("MEP voting record"))[0] == "load_eu_parliament"


def test_a_function_word_is_never_a_concept():
    """"the" is a label in another language; an English question is not about tea."""
    thesaurus = Thesaurus(EUROVOC)
    assert not thesaurus.named_in("the price of the house")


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
