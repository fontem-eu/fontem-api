"""Price-layer freshness stats for the data-quality surface.

Reads the two files the price pipeline maintains on NFS:

* ``_index.yml`` — the fetcher's per-ticker progress index
  (earliest/latest date, status, error_count), machine-written by
  ``usa-stock-price-fetcher``.
* ``universe_graph.json`` — the graph-exported ticker universe
  (``etl-price-universe`` cron), i.e. what the platform *wants*
  covered.
* ``universe_graph.stats.json`` — that export's own counts, including
  the listed entities it skipped because none of their venues maps to
  a Yahoo suffix. Those never reach the fetcher, so the index cannot
  show them.

The index parser is deliberately hand-rolled for the fetcher's flat
two-level ``yaml.safe_dump`` output — PyYAML isn't a dependency of
this image and a full YAML parser is overkill for::

    TICKER:
      earliest_date: '2004-09-22'
      latest_date: '2026-03-27'
      status: in_progress
      error_count: 0
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta

FRESH_DAYS = 7
STALE_DAYS = 30


def parse_index(path: str) -> dict[str, dict]:
    """Parse the fetcher's ``_index.yml``. Unknown lines are skipped —
    the file is machine-written, so anything surprising is better
    surfaced by the coverage numbers than by a parse crash."""
    entries: dict[str, dict] = {}
    current: str | None = None
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                if not line.startswith(" ") and line.rstrip().endswith(":"):
                    current = line.rstrip()[:-1].strip().strip("'\"")
                    entries[current] = {}
                elif current and ":" in line:
                    key, _, val = line.strip().partition(":")
                    val = val.strip().strip("'\"")
                    entries[current][key.strip()] = (
                        None if val in ("null", "~", "") else val
                    )
    except FileNotFoundError:
        return {}
    return entries


def _parse_date(raw) -> date | None:
    try:
        return datetime.strptime(str(raw), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _classify_index(index: dict, today: date) -> dict:
    """Bucket every index entry by freshness."""
    fresh = stale = no_data = never = 0
    latest_overall: date | None = None
    for entry in index.values():
        if entry.get("status") == "no_data":
            no_data += 1
            continue
        latest = _parse_date(entry.get("latest_date"))
        if latest is None:
            never += 1
            continue
        if latest_overall is None or latest > latest_overall:
            latest_overall = latest
        if latest >= today - timedelta(days=FRESH_DAYS):
            fresh += 1
        elif latest < today - timedelta(days=STALE_DAYS):
            stale += 1
    return {"fresh": fresh, "stale": stale, "no_data": no_data,
            "never": never, "latest_overall": latest_overall}


def _export_counts(data_dir: str) -> dict:
    """Listed entities the universe export saw, and how many it skipped.
    None before the first export that writes its counts."""
    try:
        with open(os.path.join(data_dir, "universe_graph.stats.json"),
                  encoding="utf-8") as fh:
            counts = json.load(fh)
    except (FileNotFoundError, ValueError):
        counts = {}
    entities = counts.get("entities")
    skipped = counts.get("skipped_no_mappable_venue")
    symbols = counts.get("symbols")
    home = counts.get("home_in_own_country")
    return {
        "universe_entities": entities,
        "universe_skipped": skipped,
        "universe_skipped_ratio": (round(skipped / entities, 3)
                                   if entities and skipped is not None
                                   else None),
        # Since 2026-11-23 the export keeps every listing Yahoo quotes and
        # picks a home: what share of the entities it prices are at home
        # in their own country (a venue-mapping regression drops this).
        "universe_listings": counts.get("listings"),
        "universe_home_own_country": home,
        "universe_home_own_country_ratio": (round(home / symbols, 3)
                                            if symbols and home is not None
                                            else None),
    }


def _listing_coverage(universe: dict, index: dict) -> dict:
    """Every listing symbol the universe names (one per venue), how many of
    them the fetcher has started and has prices for, and how many of those
    it knows the currency of (recorded since 2026-11-23)."""
    symbols = {li.get("symbol") for e in universe.values() if isinstance(e, dict)
               for li in e.get("listings") or [] if isinstance(li, dict) and li.get("symbol")}
    started = [s for s in symbols if s in index]
    with_data = [s for s in started
                 if index[s].get("status") != "no_data"
                 and _parse_date(index[s].get("latest_date")) is not None]
    with_currency = [s for s in with_data if index[s].get("currency")]
    return {
        "listing_symbols": len(symbols),
        "listing_symbols_started": len(started),
        "listing_symbols_with_data": len(with_data),
        "listing_started_ratio": (round(len(started) / len(symbols), 3)
                                  if symbols else None),
        "listing_symbols_with_currency": len(with_currency),
        "listing_currency_ratio": (round(len(with_currency) / len(with_data), 3)
                                   if with_data else None),
        "listing_currencies": sorted({index[s]["currency"] for s in with_currency}),
    }


def unconvertible(currencies: list[str] | None, client, today: date | None = None) -> list[str]:
    """The ``currencies`` (Yahoo codes: EUR, GBp) the currency service has
    no rate for in the last ten days. Price ratios need a listing's price in
    its filing's currency; a code the service can't convert (a new minor
    unit such as Kuwait's KWF) leaves those companies without ratios."""
    today = today or date.today()
    out = []
    for code in currencies or []:
        series = client.rates(code, today - timedelta(days=10), today)
        if series is None or series.rates.dropna().empty:
            out.append(code)
    return out


def _home_currency_coverage(homes: set, index: dict) -> dict:
    """A company's price ratios use its home listing, and only when the
    fetcher has recorded the currency that listing is quoted in: how many
    home symbols with prices have one."""
    with_data = [s for s in homes
                 if s in index and index[s].get("status") != "no_data"
                 and _parse_date(index[s].get("latest_date")) is not None]
    with_currency = sum(1 for s in with_data if index[s].get("currency"))
    return {
        "home_symbols_with_data": len(with_data),
        "home_symbols_with_currency": with_currency,
        "home_currency_ratio": (round(with_currency / len(with_data), 3)
                                if with_data else None),
    }


def get_price_stats(data_dir: str, today: date | None = None) -> dict:
    """Freshness + coverage summary for the DQ dashboard and the
    dq-assert prices engine."""
    today = today or date.today()
    index = parse_index(os.path.join(data_dir, "_index.yml"))
    buckets = _classify_index(index, today)
    fresh, stale = buckets["fresh"], buckets["stale"]
    no_data, never = buckets["no_data"], buckets["never"]
    latest_overall = buckets["latest_overall"]

    universe: dict = {}
    try:
        with open(os.path.join(data_dir, "universe_graph.json"),
                  encoding="utf-8") as fh:
            universe = json.load(fh)
    except (FileNotFoundError, ValueError):
        pass
    universe_symbols = {
        e.get("ticker") for e in universe.values()
        if isinstance(e, dict) and e.get("ticker")
    }
    covered = sum(1 for s in universe_symbols if s in index)

    tracked = len(index)
    with_data = tracked - no_data - never
    return {
        "tracked": tracked,
        "with_data": with_data,
        "fresh_7d": fresh,
        "stale_30d": stale,
        "no_data": no_data,
        "never_fetched": never,
        "fresh_ratio": round(fresh / with_data, 3) if with_data else 0.0,
        "latest_date_overall": (latest_overall.isoformat()
                                if latest_overall else None),
        "universe_symbols": len(universe_symbols),
        "universe_covered": covered,
        "universe_backlog": len(universe_symbols) - covered,
        "universe_coverage_ratio": (
            round(covered / len(universe_symbols), 3)
            if universe_symbols else 0.0
        ),
        **_home_currency_coverage(universe_symbols, index),
        **_export_counts(data_dir),
        **_listing_coverage(universe, index),
        "index_present": bool(index),
        "universe_present": bool(universe_symbols),
    }
