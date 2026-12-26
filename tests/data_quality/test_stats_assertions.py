"""Country statistics in the stats store (the stats engine) and their link
to :Country: the assertions that guard the OECD, EU Tax Observatory and
public-finance datasets."""
# pylint: disable=missing-function-docstring,protected-access
from __future__ import annotations

import re

from src.data_quality.assertions import catalog
from src.data_quality.assertions.catalog import BLOCK, REFS, WARN, by_id
from src.data_quality.assertions.runner import ERROR, PASS, evaluate_assertion
from src.stats_etl.countries import EU27, NUTS0_ALPHA3
from src.stats_etl.datasets import OWN_JOB_SOURCES, SEED_DATASETS


def test_stats_engine_routes_to_the_stats_runner_and_unwired_blocks():
    a = by_id()["stats.public_finance_values_in_range"]
    seen = []
    r = evaluate_assertion(a, lambda q: {}, lambda q: {},
                           stats=lambda q: seen.append(q) or {"violations": 0})
    assert r.status == PASS
    assert "fontem_stats.observation" in seen[0]
    unwired = evaluate_assertion(a, lambda q: {}, lambda q: {})
    assert unwired.status == ERROR
    assert "stats" in unwired.observed


def test_every_member_state_is_checked_for_its_nuts0_link():
    a = by_id()["refs.member_states_reach_nuts0"]
    assert a.family == REFS
    assert a.severity == BLOCK
    assert a.engine == "cypher"
    pairs = re.findall(r"\['([A-Z]{3})', '([A-Z]{2})'\]", a.query)
    assert len(pairs) == 27
    assert ("GRC", "EL") in pairs
    assert sorted(n0 for _, n0 in pairs) == sorted(EU27)
    assert all(NUTS0_ALPHA3[n0] == a3 for a3, n0 in pairs)
    ok, obs = a.evaluate({"violations": 1, "detail": "GRC "})
    assert not ok
    assert "GRC" in obs


def test_public_finance_currency_covers_every_seed_of_the_new_sources():
    own = {d.code for d in SEED_DATASETS if d.source in ("oecd", "taxobs")}
    assert own <= set(catalog.PUBLIC_FINANCE_MAX_LAG_YEARS)
    a = by_id()["stats.public_finance_current"]
    assert a.severity == WARN
    assert "dataset_stats" in a.query
    for code in catalog.PUBLIC_FINANCE_MAX_LAG_YEARS:
        assert f"'{code}'" in a.query
    ok, obs = a.evaluate({"violations": 1, "detail": "taxobs_effective_tax (empty)"})
    assert not ok
    assert "empty" in obs


def test_own_job_sources_have_a_freshness_cadence():
    q = catalog._cadence_freshness_query()
    for job in OWN_JOB_SOURCES.values():
        assert job in catalog.SOURCE_CADENCE_HOURS
        assert job in q
