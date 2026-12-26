"""Data-quality checks on national-register data (load_ftm, Zucman Z1;
src/etl/registers, Z2): every person comes from a register record and has a
name, and register links run from a company or a person to a company."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from src.data_quality.assertions import catalog
from src.data_quality.assertions.catalog import BLOCK, by_id


def test_register_link_checks_block_and_cover_every_edge_type():
    ids = ("refs.ftm_edges_between_legal_entities",
           "refs.ftm_edges_no_stub_endpoint", "refs.ftm_edges_no_selfloop",
           "keys.ftm_edges_have_source")
    for aid in ids:
        a = by_id()[aid]
        assert a.severity == BLOCK, aid
        assert a.engine == "cypher", aid
        assert "OWNS|CONTROLS|DIRECTOR_OF|REPRESENTATIVE_OF|DIRECTS" in a.query, aid


def test_people_are_allowed_and_held_to_their_register():
    """The owner's decision of 2026-11-25: people are loaded. The old guard
    is gone; these hold every person to a register record and a name."""
    assert "refs.no_person_nodes" not in by_id()
    for aid in ("keys.person_has_register", "values.person_has_name", "refs.person_no_stub",
                "refs.register_directs_person_to_company"):
        a = by_id()[aid]
        assert a.severity == BLOCK, aid
        assert a.engine == "cypher", aid
        assert "Person" in a.query, aid


def test_a_person_may_own_or_direct_but_only_a_company():
    query = by_id()["refs.ftm_edges_between_legal_entities"].query
    assert "a:Person" in query
    assert "b:Person" not in query


def test_latvian_band_passes_where_not_loaded_and_bounds_a_load():
    ev = by_id()["coverage.ftm_latvia_links_in_band"].evaluate
    assert ev({"links": 0})[0]
    assert "not loaded" in ev({"links": 0})[1]
    assert ev({"links": 16866})[0]
    assert not ev({"links": 900})[0]
    assert not ev({"links": 300000})[0]


def test_the_ftm_job_has_a_cadence():
    assert catalog.SOURCE_CADENCE_HOURS["etl-ftm-datasets"] >= 24 * 31


def test_latvias_register_job_has_a_cadence():
    assert catalog.SOURCE_CADENCE_HOURS["etl-register-lv"] >= 24 * 31


def test_the_latvian_band_counts_company_links_only():
    query = by_id()["coverage.ftm_latvia_links_in_band"].query
    assert "a:Company" in query
