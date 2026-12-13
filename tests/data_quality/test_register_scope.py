"""Checks written for TED notices, beside the national registers' contracts."""
from src.data_quality.assertions.catalog import by_id


def test_checks_of_ted_fields_look_at_ted_contracts_only():
    """DECP and BASE contracts have no cleaning stage, no eForms procedure
    code, count a purchasing system's members as tenders, and number their
    frameworks their own way."""
    for name in ("coverage.contract_cleaning_rules_present",
                 "coverage.contract_procedure_type_2026",
                 "coverage.bidder_mean_not_outlier_inflated",
                 "coverage.ted_bidder_disclosure_rate", "coverage.framework_key_present",
                 "values.framework_id_is_normalised", "values.supplier_withheld_rate_is_sane"):
        assert "c.source IS NULL" in by_id()[name].query, name


def test_the_register_price_check_follows_the_sinks_rule():
    """France's price stands in only where TED has none it trusts, and a
    doubtful one never: without that the check called 108,494 right
    contracts stale (2026-12-12)."""
    query = by_id()["values.register_price_matches_covering"].query
    assert "coalesce(s.source, '') <> 'decp-fr' OR t.value_eur IS NULL" in query
    assert "NOT coalesce(s.value_low_confidence, false)" in query
