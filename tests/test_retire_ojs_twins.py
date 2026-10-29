"""Which Official Journal copies the retirement job takes out, and what it
emits for them."""
from unittest.mock import MagicMock

from src.etl.dry_run_log import DryRunEventLog
from src.etl.retire_ojs_twins import IRI, retire, skip_reason

OJS = "2019/S 200-484950"


def _row(nid=OJS, contract_key=OJS, notices=None, held=True):
    return {"nid": nid, "contract_key": contract_key,
            "notices": [nid] if notices is None else notices, "held": held}


def test_a_reference_with_its_twin_and_nothing_else_is_retired():
    assert skip_reason(_row(), held=True) is None
    # What replaying the 2011-2013 backfill events builds: no key, no notice.
    assert skip_reason(_row(contract_key=None, notices=[]), held=True) is None


def test_anything_off_the_expected_shape_is_left_alone():
    assert skip_reason(_row(), held=False) == "no_twin"
    assert skip_reason(_row(contract_key="484950-2019"), held=True) == "contract_keyed_otherwise"
    assert skip_reason(_row(notices=[OJS, "M1"]), held=True) == "contract_has_other_notices"
    assert skip_reason(_row(nid="484950-2019"), held=True) == "not_a_reference"


def _driver(pages_by_prefix):
    """A driver whose page query answers from pages_by_prefix, one page per
    call, and whose twin check answers from each row's `held`."""
    calls = {prefix: list(pages) for prefix, pages in pages_by_prefix.items()}
    held_by_pub = {}
    for pages in pages_by_prefix.values():
        for page in pages:
            for r in page:
                held_by_pub[r["nid"].split("-")[1] + "-" + r["nid"][:4]] = r["held"]

    def run(query, **params):
        if "UNWIND $ids" in query:
            return [{"id": i, "held": held_by_pub.get(i, False)} for i in params["ids"]]
        pages = calls.get(params["prefix"], [])
        page = pages.pop(0) if pages else []
        return [{k: v for k, v in r.items() if k != "held"} for r in page]

    session = MagicMock()
    session.run.side_effect = run
    driver = MagicMock()
    driver.session.return_value.__enter__.return_value = session
    return driver


def test_emits_one_retirement_per_eligible_notice_on_its_backfill_iri():
    driver = _driver({"2019/S ": [[_row(), _row(nid="2019/S 201-485000",
                                                 contract_key="2019/S 201-485000",
                                                 held=False)]]})
    log = DryRunEventLog()
    counts = retire(driver, log, years=[2019])
    assert counts == {"retired": 1, "no_twin": 1}
    assert len(log.sample) == 1
    event = log.sample[0]
    assert event["event_type"] == "RetireContractNotice"
    assert event["iri"] == IRI.format(OJS) == "http://data.fontem.eu/id/Contract/2019/S 200-484950"
    assert event["payload"] == {"ted_notice_id": OJS, "superseded_by": "484950-2019",
                                "reason": "ojs_reference_twin"}


def test_limit_stops_the_run():
    rows = [_row(nid=f"2019/S 200-48495{i}", contract_key=f"2019/S 200-48495{i}")
            for i in range(5)]
    log = DryRunEventLog()
    counts = retire(_driver({"2019/S ": [rows]}), log, years=[2019], limit=3)
    assert counts["retired"] == 3
    assert log.total == 3
