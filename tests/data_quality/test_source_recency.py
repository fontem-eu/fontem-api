"""Evaluators and cadences of the assertions for UCDP conflicts, COW
territorial changes and the EU sanctions regimes."""
from __future__ import annotations

from datetime import date

from src.data_quality.assertions import catalog


def test_year_within():
    ev = catalog.year_within("newest_year", 2, "UCDP newest year")
    this = date.today().year
    assert ev({"newest_year": this - 1})[0] is True
    assert ev({"newest_year": this - 2})[0] is True
    ok, obs = ev({"newest_year": this - 3})
    assert ok is False
    assert "3 years back (limit 2)" in obs
    assert ev({"newest_year": None}) == (False, "UCDP newest year: nothing loaded yet")


def test_date_within_days():
    ev = catalog.date_within_days("retrieved", 3, "Sanctions Map read")
    assert ev({"retrieved": date.today().isoformat()})[0] is True
    four_ago = date.fromordinal(date.today().toordinal() - 4).isoformat()
    ok, obs = ev({"retrieved": four_ago})
    assert ok is False
    assert "4 days old (limit 3)" in obs
    assert ev({})[0] is False


def test_new_sources_have_a_cadence():
    """The per-source jobs and the sanctions projection are held to their
    schedules by freshness.sources_within_cadence."""
    for job in ("etl-ucdp-conflicts", "etl-cow-territorial-changes", "etl-sanctions-regimes"):
        assert job in catalog.SOURCE_CADENCE_HOURS
        assert f"('{job}', " in catalog._cadence_freshness_query()  # pylint: disable=protected-access
