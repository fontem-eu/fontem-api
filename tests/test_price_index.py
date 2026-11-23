"""Tests for the price-layer DQ stats (index parser + summary)."""
import json
from datetime import date
from pathlib import Path

from src.data_quality.price_index import get_price_stats, parse_index

INDEX = """4IG.BD:
  earliest_date: '2004-09-22'
  latest_date: '2026-07-01'
  status: in_progress
  error_count: 0
OLD.PA:
  earliest_date: '2010-01-04'
  latest_date: '2026-05-01'
  status: in_progress
  error_count: 0
DEAD.L:
  earliest_date: null
  latest_date: null
  status: no_data
  error_count: 1
"""


def _write(tmp_path: Path, index: str | None = INDEX,
           universe: dict | None = None):
    if index is not None:
        (tmp_path / "_index.yml").write_text(index, encoding="utf-8")
    if universe is not None:
        (tmp_path / "universe_graph.json").write_text(
            json.dumps(universe), encoding="utf-8")


def test_parse_index_reads_flat_two_level_yaml(tmp_path: Path):
    _write(tmp_path)
    idx = parse_index(str(tmp_path / "_index.yml"))
    assert idx["4IG.BD"]["latest_date"] == "2026-07-01"
    assert idx["DEAD.L"]["status"] == "no_data"
    assert idx["DEAD.L"]["latest_date"] is None


def test_parse_index_missing_file_is_empty(tmp_path: Path):
    assert not parse_index(str(tmp_path / "_index.yml"))


def test_stats_classify_fresh_stale_no_data(tmp_path: Path):
    _write(tmp_path, universe={
        "g1": {"ticker": "4IG.BD"},        # tracked
        "g2": {"ticker": "NEW.PA"},        # backlog
    })
    stats = get_price_stats(str(tmp_path), today=date(2026, 7, 4))
    assert stats["tracked"] == 3
    assert stats["fresh_7d"] == 1          # 4IG.BD (2026-07-01)
    assert stats["stale_30d"] == 1         # OLD.PA (2026-05-01)
    assert stats["no_data"] == 1           # DEAD.L
    assert stats["universe_symbols"] == 2
    assert stats["universe_covered"] == 1
    assert stats["universe_backlog"] == 1
    assert stats["index_present"] is True
    assert stats["universe_present"] is True


def test_stats_survive_missing_files(tmp_path: Path):
    stats = get_price_stats(str(tmp_path), today=date(2026, 7, 4))
    assert stats["tracked"] == 0
    assert stats["index_present"] is False
    assert stats["universe_present"] is False
    assert stats["fresh_ratio"] == 0.0


def test_stats_carry_the_exports_skipped_share(tmp_path: Path):
    """The export's skipped entities never reach the index, so the share
    comes from the export's own counts (2026-11-21: 11,513 of 39,387)."""
    _write(tmp_path, universe={"g1": {"ticker": "4IG.BD"}})
    (tmp_path / "universe_graph.stats.json").write_text(json.dumps({
        "entities": 39387, "symbols": 25605, "funds": 0,
        "skipped_no_mappable_venue": 11513, "unmapped_venues": {"GW": 5671},
    }), encoding="utf-8")
    stats = get_price_stats(str(tmp_path), today=date(2026, 7, 4))
    assert stats["universe_entities"] == 39387
    assert stats["universe_skipped"] == 11513
    assert stats["universe_skipped_ratio"] == 0.292


def test_stats_without_export_counts_say_so(tmp_path: Path):
    _write(tmp_path, universe={"g1": {"ticker": "4IG.BD"}})
    stats = get_price_stats(str(tmp_path), today=date(2026, 7, 4))
    assert stats["universe_entities"] is None
    assert stats["universe_skipped_ratio"] is None


def test_stats_say_how_many_priced_entities_are_at_home(tmp_path: Path):
    """The export since 2026-11-23 picks a home listing; its share in the
    entity's own country falls when a home market loses its Yahoo suffix."""
    _write(tmp_path, universe={"g1": {"ticker": "4IG.BD"}})
    (tmp_path / "universe_graph.stats.json").write_text(json.dumps({
        "entities": 41146, "symbols": 22540, "listings": 68355,
        "home_in_own_country": 21085, "skipped_no_mappable_venue": 17324,
    }), encoding="utf-8")
    stats = get_price_stats(str(tmp_path), today=date(2026, 7, 4))
    assert stats["universe_listings"] == 68355
    assert stats["universe_home_own_country_ratio"] == 0.935


def test_stats_count_the_listing_symbols_the_fetcher_has_reached(tmp_path: Path):
    _write(tmp_path, universe={
        "g1": {"ticker": "4IG.BD", "listings": [
            {"symbol": "4IG.BD", "home": True}, {"symbol": "4IG.F"}, {"symbol": "4IG.SG"}]},
        "g2": {"ticker": "DEAD.L", "listings": [{"symbol": "DEAD.L", "home": True}]},
    })
    stats = get_price_stats(str(tmp_path), today=date(2026, 7, 4))
    # the index knows 4IG.BD (prices) and DEAD.L (no data); 4IG.F/.SG not yet
    assert (stats["listing_symbols"], stats["listing_symbols_started"],
            stats["listing_symbols_with_data"]) == (4, 2, 1)
    assert stats["listing_started_ratio"] == 0.5


def test_stats_say_how_many_listings_with_prices_have_a_currency(tmp_path: Path):
    index = INDEX.replace("4IG.BD:\n", "4IG.BD:\n  currency: HUF\n")
    _write(tmp_path, index=index, universe={"g1": {"ticker": "4IG.BD", "listings": [
        {"symbol": "4IG.BD", "home": True}, {"symbol": "OLD.PA"}, {"symbol": "DEAD.L"}]}})
    stats = get_price_stats(str(tmp_path), today=date(2026, 7, 4))
    # 4IG.BD and OLD.PA have prices (DEAD.L none); only 4IG.BD's currency is known
    assert (stats["listing_symbols_with_currency"], stats["listing_currency_ratio"]) == (1, 0.5)
