"""Evaluators for the goods-trade assertions (load_eu_trade)."""
from datetime import date, timedelta

from src.data_quality.assertions import catalog


def test_in_band_fails_on_a_drop_and_on_a_double_count():
    ev = catalog.in_band("kt", 100, 130, "crude")
    assert ev({"kt": 114})[0]
    assert not ev({"kt": 57})[0]       # a reporter went missing
    assert not ev({"kt": 228})[0]      # loaded twice
    assert not ev({})[0]               # nothing loaded


def test_month_within_days_counts_from_the_month_end():
    ev = catalog.month_within_days("latest", 100, "trade")
    recent = (date.today() - timedelta(days=40)).strftime("%Y-%m")
    stale = (date.today() - timedelta(days=200)).strftime("%Y-%m")
    assert ev({"latest": recent})[0]
    assert not ev({"latest": stale})[0]
    ok, obs = ev({"latest": None})
    assert not ok
    assert "nothing loaded" in obs
