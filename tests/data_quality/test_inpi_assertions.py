"""Checks written after reading INPI's first load by eye (2026-12-13)."""
import pytest
from fontem_event_schemas.integrity import UNCLASSIFIED_PROCEDURES

from src.data_quality.assertions.catalog import BLOCK, WARN, by_id
from src.etl.company_dates import FILLER_DAYS, real_creation_date


def _verdict(name, row):
    return by_id()[name].evaluate(row)[0]


@pytest.mark.parametrize("name", [
    "values.inpi_stake_has_no_percentage",
    "grain.one_owner_of_the_whole",
    "values.nobody_runs_a_struck_off_company",
])
def test_what_cannot_be_blocks_at_the_first_one(name):
    assert by_id()[name].severity == BLOCK
    assert _verdict(name, {"violations": 0})
    assert not _verdict(name, {"violations": 1})


def test_what_needs_a_look_only_warns():
    for name in ("grain.one_majority_owner", "values.person_is_a_person",
                 "grain.nobody_runs_150_companies", "values.company_ended_after_it_began",
                 "values.company_creation_date_is_a_date"):
        assert by_id()[name].severity == WARN
        assert not _verdict(name, {"violations": 2, "total": 100, "detail": "X"})


def test_the_owner_checks_compare_holders_within_one_source():
    """Two registers naming one parent each are no contradiction."""
    for name in ("grain.one_owner_of_the_whole", "grain.one_majority_owner"):
        query = by_id()[name].query
        assert "WITH c, r.source_dataset AS ds, count(DISTINCT o)" in query
        assert "coalesce(r.current, r.valid_to IS NULL)" in query


def test_one_chair_may_leave_but_not_two():
    name = "golden.boards_everyone_knows"
    assert _verdict(name, {"found": 5}) and _verdict(name, {"found": 4})
    assert not _verdict(name, {"found": 3})


def test_the_boards_are_read_over_the_joined_records():
    """EDF's officers hang on its LEI record, not on the one with the number."""
    assert "[:SAME_AS*1..3]" in by_id()["golden.boards_everyone_knows"].query


def test_the_shares_have_a_limit():
    assert _verdict("coverage.register_twins_joined", {"permille": 30})
    assert not _verdict("coverage.register_twins_joined", {"permille": 31})
    assert _verdict("coverage.contracts_after_strike_off", {"permille": 3})
    assert not _verdict("coverage.contracts_after_strike_off", {"permille": 11})


def test_the_check_and_the_loaders_agree_on_filler():
    query = by_id()["values.company_creation_date_is_a_date"].query
    assert all(day in query for day in FILLER_DAYS)


@pytest.mark.parametrize("raw,kept", [
    ("1999-10-16T00:00:00Z", True), ("1140-01-01", True),
    ("1900-01-01T00:00:00+01:00", False), ("1901-01-01", False),
    ("0021-03-14", False), ("", False), (None, False),
])
def test_a_filler_date_is_no_date(raw, kept):
    assert real_creation_date(raw) == (raw if kept else None)


def test_two_companies_on_one_node_are_told_from_a_mistyped_vat():
    """The key in a French VAT number: 12 + 3 * (number mod 97), mod 97."""
    check = by_id()["grain.one_company_a_node"]
    assert "(12 + 3 * (toInteger(in_vat) % 97)) % 97 = key" in check.query
    assert (12 + 3 * (831133772 % 97)) % 97 == 32  # Amarante: FR32 831133772
    assert (12 + 3 * (768605166 % 97)) % 97 != 31  # Kiloutou's, mistyped
    assert not _verdict("grain.one_company_a_node", {"violations": 1, "detail": "X"})


def test_the_lag_is_the_consumers_that_runs():
    query = by_id()["linguistics.embedding_sink_lag"].query
    assert "consumer_name = 'embedding_sink')" in query


def test_the_check_names_the_procedures_the_flags_leave_out():
    query = by_id()["values.other_procedure_flags_nothing"].query
    assert all(f"'{code}'" in query for code in UNCLASSIFIED_PROCEDURES)
