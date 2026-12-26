"""The price layer's assertions: what each passes and fails, and that the ones
reading another job's output read what that job writes."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import re
from collections import Counter
from unittest.mock import patch

import pytest

from src.data_quality.assertions.catalog import ASSERTIONS, by_id
from src.data_quality.assertions.runner import evaluate_assertion
from src.etl import unlink_foreign_listings as unlink_job


def test_prices_engine_unwired_warns_not_crashes():
    """Environments without the price mount leave the prices engine
    unwired — its WARN assertions must degrade to WARN, never ERROR."""
    prices_assertions = [a for a in ASSERTIONS if a.engine == "prices"]
    assert prices_assertions, "expected price-layer assertions"
    for a in prices_assertions:
        res = evaluate_assertion(a, cypher=lambda q: {}, sql=lambda q: {})
        assert res.status == "warn", (a.id, res.status)


def test_price_freshness_evaluators():
    fresh = by_id()["freshness.price_data_fresh"]
    ok, _ = fresh.evaluate({"fresh_ratio": 0.9, "fresh_7d": 9, "with_data": 10})
    assert ok
    bad, _ = fresh.evaluate({"fresh_ratio": 0.1})
    assert not bad
    present = by_id()["freshness.price_index_present"]
    ok, _ = present.evaluate({"index_present": True, "universe_present": True})
    assert ok
    missing, _ = present.evaluate({"index_present": False,
                                   "universe_present": True})
    assert not missing


def test_the_home_market_check_fails_when_prices_move_abroad():
    check = by_id()["pipeline.universe_home_in_own_country"]
    ok, obs = check.evaluate({"universe_home_own_country_ratio": 0.935,
                              "universe_home_own_country": 21085,
                              "universe_symbols": 22540})
    assert ok
    assert "21085 of 22540" in obs
    assert not check.evaluate({"universe_home_own_country_ratio": 0.6})[0]
    # An export older than the home pick has no ratio: nothing to judge yet.
    assert check.evaluate({"universe_home_own_country_ratio": None})[0]


def _unlinked(summary: str) -> int:
    """What the check's SQL reads from a run's summary: Postgres's
    substring(... from pattern) is the first group of the pattern's match,
    and coalesce makes no match a zero."""
    query = by_id()["pipeline.listing_unlinks_quiet"].query
    pattern = re.search(r"substring\(summary from '([^']+)'\)", query).group(1)
    match = re.search(pattern, summary)
    return int(match.group(1)) if match else 0


@pytest.mark.parametrize("argv, counted", [([], 16170), (["--dry-run"], 0)])
def test_the_unlinks_check_reads_the_count_a_run_writes(argv, counted):
    """The check parses unlink_foreign_listings' summary; reworded, it would
    read zero and stay green. A dry run emits nothing and is not counted."""
    with patch.object(unlink_job, "GraphDatabase"), \
            patch.object(unlink_job, "EventLog"), \
            patch("src.etl._gleif_isin_bulk.load_isin_owners", return_value={}), \
            patch.object(unlink_job, "unlink",
                         return_value=Counter(unlink=16170, owner_not_on_listing=3)):
        assert unlink_job.main(argv) == 0
    assert _unlinked(unlink_job.LAST_SUMMARY) == counted


def test_the_unlinks_check_warns_on_hundreds():
    check = by_id()["pipeline.listing_unlinks_quiet"]
    assert check.evaluate({"n": 4})[0]
    assert not check.evaluate({"n": 16170})[0]


def test_the_currency_check_fails_when_the_fetcher_stops_saying():
    check = by_id()["pipeline.listing_currency_known"]
    ok, obs = check.evaluate({"listing_currency_ratio": 0.97,
                              "listing_symbols_with_currency": 970,
                              "listing_symbols_with_data": 1000})
    assert ok
    assert "970 of 1000" in obs
    assert not check.evaluate({"listing_currency_ratio": 0.0})[0]
