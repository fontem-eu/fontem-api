"""unlink_foreign_listings: which links go, and what is emitted for them."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import io
import json
from unittest.mock import MagicMock

from fontem_event_schemas import validate

from src.etl import unlink_foreign_listings as job

BOUYGUES = {"gmr_id": "cd4d1c19-4e75-5a8e-8fb8-3b2fdb315b8a",
            "lei": "969500MOCLNQFNZN0D63", "name": "BOUYGUES"}
BIG_YELLOW = {"gmr_id": "63856f05-5c72-59c4-96c5-621a073319c1",
              "lei": "213800W7Q4V2ZI8LIW31", "name": "BIG YELLOW GROUP PLC"}
COSTAIN = {"gmr_id": "1555e25c-6aeb-58f5-8750-3aa8d4bb7d60",
           "lei": "213800PKIJBZ2EDTKC88", "name": "COSTAIN GROUP PLC"}
COSTCO_LEI = "29DX7H14B9S6O3FD6V18"
OWNERS = {"GB0002869419": frozenset({BIG_YELLOW["lei"]}),
          "US22160K1051": frozenset({COSTCO_LEI})}


def _listing(ticker, venue, isin, *holders, mic=None):
    return {"ticker": ticker, "venue": venue, "mic": mic, "isin": isin,
            "holders": list(holders)}


def test_the_issuer_keeps_its_listing_and_the_other_company_goes():
    b9y = _listing("B9Y", "GR", "GB0002869419", BIG_YELLOW, BOUYGUES)
    assert [(h["name"], v) for h, v in job.verdicts(b9y, OWNERS)] == [
        ("BIG YELLOW GROUP PLC", "owner"), ("BOUYGUES", "unlink")]


def test_a_contradicting_link_stays_for_review_when_the_issuer_is_not_on_the_listing():
    cost = _listing("COST", "UN", "US22160K1051", COSTAIN)
    assert job.verdicts(cost, OWNERS) == [(COSTAIN, "owner_not_on_listing")]
    assert job.verdicts(cost, OWNERS, include_unowned=True) == [(COSTAIN, "unlink")]


def test_no_evidence_leaves_the_link_alone():
    unknown = _listing("XYZ", "GR", "DE0000000001", BOUYGUES)
    no_lei = _listing("B9Y", "GR", "GB0002869419", {**BOUYGUES, "lei": None}, BIG_YELLOW)
    assert job.verdicts(unknown, OWNERS) == [(BOUYGUES, "isin_unknown_to_gleif")]
    assert job.verdicts(no_lei, OWNERS)[0][1] == "company_has_no_lei"


def test_the_unlink_names_the_venue_the_way_the_listing_is_keyed():
    by_exchange = job.unlink_payload(
        _listing("B9Y", "GR", "GB0002869419", BOUYGUES), BOUYGUES, OWNERS)
    by_mic = job.unlink_payload(
        _listing("B9Y", "XETR", "GB0002869419", BOUYGUES, mic="XETR"), BOUYGUES, OWNERS)
    no_venue = job.unlink_payload(
        _listing("B9Y", "", "GB0002869419", BOUYGUES), BOUYGUES, OWNERS)
    assert by_exchange == {"ticker": "B9Y", "company_gmr_id": BOUYGUES["gmr_id"],
                           "exchange": "GR", "isin": "GB0002869419",
                           "reason": "isin_owned_by_other_lei",
                           "owner_leis": [BIG_YELLOW["lei"]]}
    assert by_mic["mic"] == "XETR"
    assert "exchange" not in by_mic
    assert "mic" not in no_venue
    assert "exchange" not in no_venue
    for payload in (by_exchange, by_mic, no_venue):
        validate("UnlinkListing", 1, payload)


class _Driver:
    def __init__(self, records):
        self._records = records

    def session(self):
        records = self._records

        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def run(self, _cypher, **_params):
                return iter(records)
        return _Session()


def test_the_run_emits_unlinks_in_batches_and_reports_what_it_leaves():
    records = [_listing("B9Y", "GR", "GB0002869419", BIG_YELLOW, BOUYGUES),
               _listing("B9Y", "GY", "GB0002869419", BIG_YELLOW, BOUYGUES),
               _listing("COST", "UN", "US22160K1051", COSTAIN)]
    log, emit = MagicMock(), MagicMock()
    log.batch.return_value.__enter__ = MagicMock(return_value=emit)
    log.batch.return_value.__exit__ = MagicMock(return_value=False)
    report = io.StringIO()
    counts = job.unlink(_Driver(records), log, OWNERS, report=report, batch_size=1)
    assert counts == {"owner": 2, "unlink": 2, "owner_not_on_listing": 1}
    sent = [(c.args[0], c.kwargs["iri"].rsplit("/", 2)[-2:], c.kwargs["payload"]["exchange"])
            for c in emit.upsert.call_args_list]
    assert sent == [("UnlinkListing", ["Listing", "B9Y"], "GR"),
                    ("UnlinkListing", ["Listing", "B9Y"], "GY")]
    assert log.batch.call_count == 2
    (line,) = report.getvalue().splitlines()
    assert json.loads(line)["name"] == "COSTAIN GROUP PLC"
