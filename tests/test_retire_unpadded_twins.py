"""Which copies of a TED notice the job retires, and what it emits."""
from unittest.mock import MagicMock

from src.etl.dry_run_log import DryRunEventLog
from src.etl.retire_unpadded_twins import padded, retire


def _driver(*rows):
    session = MagicMock()
    session.run.return_value = [{"nid": nid, "held": held} for nid, held in rows]
    driver = MagicMock()
    driver.session.return_value.__enter__.return_value = session
    return driver


def test_the_padded_form_has_six_digits():
    assert padded("92074-2023") == "092074-2023"
    assert padded("7-2021") == "000007-2021"
    assert padded("592074-2023") == "592074-2023"


def test_a_copy_is_retired_for_the_notice_that_stays():
    log = DryRunEventLog()
    counts = retire(_driver(("92074-2023", True), ("10-2020", False)), log)
    assert counts == {"retired": 1, "no_twin": 1}
    event = log.sample[0]
    assert event["event_type"] == "RetireContractNotice"
    assert event["iri"] == "http://data.fontem.eu/id/Contract/92074-2023"
    assert event["payload"] == {"ted_notice_id": "92074-2023", "superseded_by": "092074-2023",
                                "reason": "unpadded_number_twin"}


def test_limit_stops_the_run():
    log = DryRunEventLog()
    retire(_driver(*[(f"9207{i}-2023", True) for i in range(5)]), log, limit=3)
    assert log.total == 3
