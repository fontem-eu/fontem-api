"""Data-quality checks on company-to-company register links (load_ftm,
Zucman Z1): the graph keeps no people, and the links only join companies."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from src.data_quality.assertions import catalog
from src.data_quality.assertions.catalog import BLOCK, by_id


def test_register_link_checks_block_and_cover_every_edge_type():
    ids = ("refs.no_person_nodes", "refs.ftm_edges_between_legal_entities",
           "refs.ftm_edges_no_stub_endpoint", "refs.ftm_edges_no_selfloop",
           "keys.ftm_edges_have_source")
    for aid in ids:
        a = by_id()[aid]
        assert a.severity == BLOCK and a.engine == "cypher", aid
    for aid in ids[1:]:
        assert "OWNS|CONTROLS|DIRECTOR_OF|REPRESENTATIVE_OF" in by_id()[aid].query, aid


def test_latvian_band_passes_where_not_loaded_and_bounds_a_load():
    ev = by_id()["coverage.ftm_latvia_links_in_band"].evaluate
    assert ev({"links": 0})[0]
    assert "not loaded" in ev({"links": 0})[1]
    assert ev({"links": 16866})[0]
    assert not ev({"links": 900})[0]
    assert not ev({"links": 300000})[0]


def test_the_ftm_job_has_a_cadence():
    assert catalog.SOURCE_CADENCE_HOURS["etl-ftm-datasets"] >= 24 * 31
