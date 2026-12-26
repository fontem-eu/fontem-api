"""The EU Recovery Fund checks (load_rrf_recipients): present, wired, in step."""
# pylint: disable=missing-function-docstring
import re

from src.data_quality.assertions import catalog
from src.etl import load_rrf_recipients as rrf

_BY_ID = {a.id: a for a in catalog.ASSERTIONS}
_RRF = {
    "coverage.rrf_all_member_state_plans": catalog.WARN,
    "coverage.rrf_rows_per_member_state": catalog.WARN,
    "values.rrf_totals_match_the_export": catalog.BLOCK,
    "refs.rrf_disclosure_has_company_and_plan": catalog.BLOCK,
    "values.rrf_no_natural_persons": catalog.BLOCK,
}


def test_every_rrf_check_is_in_the_catalog_with_its_severity():
    for aid, severity in _RRF.items():
        assert _BY_ID[aid].severity == severity, aid
        assert _BY_ID[aid].engine == "cypher"
        assert "system:'eu-rrf'" in _BY_ID[aid].query


def test_the_cronjob_has_a_cadence():
    assert catalog.SOURCE_CADENCE_HOURS["etl-rrf-recipients"] == 840


def test_the_fund_label_is_the_loaders():
    for aid in ("coverage.rrf_all_member_state_plans",
                "refs.rrf_disclosure_has_company_and_plan"):
        assert f"label:'{rrf.FUND_LABEL}'" in _BY_ID[aid].query


def test_totals_and_rows_name_the_member_states_that_fail():
    ok, obs = _BY_ID["values.rrf_totals_match_the_export"].evaluate(
        {"violations": 2, "detail": "FIN 87/88, MLT 1/?"})
    assert not ok
    assert "FIN 87/88" in obs
    assert _BY_ID["coverage.rrf_rows_per_member_state"].evaluate(
        {"violations": 0, "detail": ""})[0]


def test_plans_need_all_27():
    ev = _BY_ID["coverage.rrf_all_member_state_plans"].evaluate
    assert ev({"found": 27})[0]
    assert not ev({"found": 20})[0]


def test_the_person_check_spares_every_plain_word_the_loader_spares():
    # Malta's "National Blood Transfusion Centre" has no usable ID and four
    # capitalised words; the loader keeps it because of "centre". A shorter
    # list here flagged it on the shared graph (2026-11-22).
    words = re.search(r"\(([^)]*)\)", rrf._ORG_WORDS.pattern).group(1)  # pylint: disable=protected-access
    plain = [w for w in words.split("|") if "\\" not in w and "/" not in w]
    query = _BY_ID["values.rrf_no_natural_persons"].query
    for word in plain:
        assert re.search(rf"[(|]{re.escape(word)}[|)]", query), word
