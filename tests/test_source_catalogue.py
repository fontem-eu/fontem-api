"""The source catalogue (owner's decision of 2026-12-05): the datasets and
data sources the platform uses or could use, emitted to the graph as
:DataSource and :SourceCategory nodes.

src/catalogue/sources.yaml is curated by hand; these tests are what keeps it
honest: ids unique, countries real, national sources in a category, every
loader the platform runs listed, and every event a valid one."""
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import pycountry
import pytest
from fontem_event_schemas import validate

from src.catalogue import model
from src.etl import load_source_catalogue as job
from src.etl.other_sources import OTHER_SOURCES
from src.etl.registry import discover


@pytest.fixture(scope="module")
def raw():
    return model.read()


@pytest.fixture(scope="module")
def built(raw):
    return model.build(raw, last_success={"etl-register-lv": "2026-12-05T15:33:18+00:00"})


def test_ids_are_unique(built):
    ids = [e["source_id"] for e in built.sources]
    assert len(ids) == len(set(ids))
    cats = [c["category_id"] for c in built.categories]
    assert len(cats) == len(set(cats))


def test_countries_are_real_alpha_3_codes(built):
    for e in built.sources:
        if "country" in e:
            assert pycountry.countries.get(alpha_3=e["country"]), e["source_id"]


def test_a_national_source_has_a_category_and_a_country_and_no_other_does(built):
    categories = {c["category_id"] for c in built.categories}
    for e in built.sources:
        if e["scope"] == "national":
            assert e["category"] in categories, e["source_id"]
            assert e["country"], e["source_id"]
        else:
            assert "category" not in e, e["source_id"]
            assert "country" not in e, e["source_id"]


def test_every_category_has_an_instance(built):
    used = {e["category"] for e in built.sources if e["scope"] == "national"}
    assert used == {c["category_id"] for c in built.categories}


def test_every_loader_the_platform_runs_is_in_the_catalogue(raw):
    # A new loader must say where it sits in the catalogue (or that it is a
    # tool, not a source) in the same PR.
    producers = {d.producer for d in (*discover(), *OTHER_SOURCES)}
    listed = set(raw["loaded"]) | set(raw["not_sources"])
    assert producers - listed == set(), "add these producers to src/catalogue/sources.yaml"
    assert listed - producers == set(), "these catalogue overlays name no producer"


def test_a_loaded_source_takes_its_description_from_its_loader(built):
    lv = built.by_id["lv-company-register"]
    described = {d.producer: d for d in discover()}["register_lv"]
    assert lv["name"] == described.label
    assert lv["summary"] == described.summary
    assert lv["publisher"] == described.references[0]["publisher"]
    assert lv["url"] == described.references[0]["url"]
    assert lv["producer"] == "register_lv"
    assert lv["dataset_keys"] == ["lv_business_register"]


def test_a_loader_with_a_successful_run_is_loaded_and_dated(built):
    lv = built.by_id["lv-company-register"]
    assert lv["status"] == "loaded"
    assert lv["last_loaded_at"] == "2026-12-05T15:33:18+00:00"


def test_a_loader_that_never_ran_here_is_planned_not_loaded(built):
    # Portugal's BASE loader exists, but its CronJob is off in prod.
    base = built.by_id["pt-base-procurement"]
    assert base["status"] == "planned"
    assert "has not run in this environment" in base["status_note"]
    assert "last_loaded_at" not in base


def test_a_source_no_cronjob_refreshes_can_be_declared_loaded(built):
    assert built.by_id["eu-cpv"]["status"] == "loaded"


def test_statuses_and_scopes_are_the_schema_s(built):
    for e in built.sources:
        assert e["status"] in ("loaded", "planned", "not_loaded", "restricted")
        assert e["scope"] in ("worldwide", "eu", "national")


def test_every_event_is_valid_and_national_sources_are_linked(built):
    events = job.events(built)
    for event_type, _iri, payload in events:
        validate(event_type, 1, payload)
    links = [(p["src_iri"], p["predicate"], p["dst_iri"])
             for t, _i, p in events if t == "UpsertRelationship"]
    base = "http://data.fontem.eu/id/"
    assert (f"{base}DataSource/lv-company-register", "inCategory",
            f"{base}SourceCategory/company_register") in links
    assert (f"{base}DataSource/lv-company-register", "covers", f"{base}Country/LVA") in links
    assert not any(src.endswith("/eu-ted") for src, _p, _d in links)


def test_a_relationship_event_has_its_own_subject(built):
    # Virtuoso wipes an event's subject before inserting: the source's own
    # triples must not live under a link's IRI.
    iris = [iri for t, iri, _p in job.events(built) if t == "UpsertRelationship"]
    assert all(iri.endswith(("/category", "/country")) for iri in iris)
    assert len(iris) == len(set(iris))


def test_no_public_text_names_the_private_tracker(built):
    # The issue field stays internal (the API drops it); every other field
    # is served as is, so none may name the tracker.
    for e in built.sources:
        for k, v in e.items():
            if k != "issue":
                assert "gitops#" not in str(v), (e["source_id"], k)
