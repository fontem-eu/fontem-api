"""Export the graph's listed entities as a Yahoo-Finance ticker universe.

The price layer is file-driven: ``usa-stock-price-fetcher`` downloads
EOD OHLCV for every symbol in its ticker sources and the API serves
them straight off NFS. This exporter writes the graph's listed entities
(Company or InvestmentFund) in the ``{key: {"ticker": ...}}`` shape the
fetcher reads, keyed by gmr_id:

* ``ticker``: the entity's primary symbol, its home listing where it has
  one: a venue in its own country, the one most of that country's companies
  call home on Yahoo first (map_venues' home share: Xetra for German
  shares, not Berlin);
* ``listings``: every listing Yahoo quotes, one per venue, with the venue's
  MIC, name and country, so prices can be shown per exchange.

A listing's venue and Yahoo symbol come from the graph's :Venue nodes
(load_venues, the ISO 10383 MIC list, and map_venues, which asks OpenFIGI
and Yahoo what they call each venue): the listing's MIC, else its OpenFIGI
exchange code, names the venue; the venue's Yahoo suffix makes the symbol.
A listing whose venue Yahoo does not quote has no symbol, and an entity
with none is skipped and counted, its codes in the run summary.

Ordering matters: the fetcher starts NEW tickers in file order, so
entities that have won public contracts come first.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections import Counter

import pycountry
from neo4j import GraphDatabase

from src.etl.map_venues import yahoo_ticker

logger = logging.getLogger(__name__)

# The run's one-line outcome; src.etl._run_wrapper copies it into etl_run.
LAST_SUMMARY: str | None = None

#: A run whose primary symbols fall below this share of the previous
#: universe's does not replace it: a venue mapping that went missing would
#: otherwise take most companies' prices offline overnight.
MIN_KEEP_RATIO = 0.5

FETCH_VENUES = """
MATCH (v:Venue)
WHERE v.yahoo_suffix IS NOT NULL OR v.openfigi_codes IS NOT NULL
RETURN v.mic AS mic, v.name AS name, v.country AS country,
       v.market_category AS category, v.level AS level,
       v.openfigi_codes AS codes, v.yahoo_suffix AS suffix,
       v.yahoo_home_share AS home_share, v.yahoo_codes AS yahoo_codes
"""

FETCH_LISTED_ENTITIES = """
MATCH (e)-[:LISTED_AS]->(l:Listing)
WHERE (e:Company OR e:InvestmentFund) AND l.active <> false
WITH e, collect({ticker: l.ticker, exchange: l.exchange, mic: l.mic,
                 isin: l.isin, currency: l.currency}) AS ls
RETURN e.gmr_id AS gmr_id, e.name AS name, e.country AS country,
       (e:InvestmentFund) AS is_fund,
       EXISTS { (e)<-[:AWARDED_TO]-() } AS has_contracts,
       ls AS listings
"""


class VenueIndex:
    """The graph's venues by MIC and by OpenFIGI exchange code."""

    def __init__(self, venues: list[dict]):
        self.by_mic = {v["mic"]: v for v in venues}
        self.by_code: dict[str, list[dict]] = {}
        for v in venues:
            for code in v.get("codes") or []:
                self.by_code.setdefault(code, []).append(v)

    #: ISO 10383 market categories of venues whose listings are priced:
    #: regulated markets and the exchanges ISO leaves unspecified (NYSE,
    #: Xetra, Borsa Italiana). Trading platforms and OTC are not: their
    #: OpenFIGI tickers ('APLEUSD') are not Yahoo symbols.
    PRICED_CATEGORIES = frozenset({"RMKT", "NSPD"})

    def venue_of(self, listing: dict) -> dict | None:
        """The listing's venue: its MIC's, else the one its exchange code
        names. A code on several venues Yahoo quotes names one when they
        share a suffix (the same quote): that venue, or, when it is several
        (the SEC list's composite US), a venue known only by that suffix and
        the country they share."""
        mic = (listing.get("mic") or "").strip().upper()
        if mic in self.by_mic:
            return self.by_mic[mic]
        code = (listing.get("exchange") or "").strip()
        named = self.by_code.get(code, [])
        venues = [v for v in named if v.get("suffix") is not None]
        if len({v["suffix"] for v in venues}) != 1:
            return None
        if len(named) == 1:
            return venues[0]
        # On several venues (the SEC list's US sits on Nasdaq Global Market
        # and on a venue Yahoo does not quote): the code names none of them.
        countries = {v.get("country") for v in venues}
        return {"mic": None, "name": None, "suffix": venues[0]["suffix"],
                "country": countries.pop() if len(countries) == 1 else None,
                "category": "NSPD", "level": None,
                "yahoo_codes": sorted({c for v in venues for c in v.get("yahoo_codes") or []})}

    def priced(self) -> int:
        """Venues Yahoo quotes."""
        return sum(1 for v in self.by_mic.values() if v.get("suffix") is not None)


def symbol_of(listing: dict, venue: dict | None) -> str | None:
    """Ticker plus the venue's Yahoo suffix; None for a listing whose ticker
    is its ISIN (FIRDS names an instrument, not a symbol) or whose venue
    Yahoo does not quote."""
    ticker = (listing.get("ticker") or "").strip()
    if not ticker or ticker == listing.get("isin") or venue is None:
        return None
    if venue.get("category") not in VenueIndex.PRICED_CATEGORIES:
        return None
    # Listed under the venue's MIC, or under a code whose listings Yahoo
    # quotes: OpenFIGI's currency lines share London with LN (SHELUSD).
    by_mic = bool(venue.get("mic")) and (listing.get("mic") or "").strip().upper() == venue["mic"]
    if not by_mic and listing.get("exchange") not in (venue.get("yahoo_codes") or []):
        return None
    suffix = venue.get("suffix")
    if suffix is None:
        return None
    base = yahoo_ticker(ticker)
    return f"{base}.{suffix}" if suffix else base


#: ISO 4217 currency codes (pycountry's data).
CURRENCIES = frozenset(c.alpha_3 for c in pycountry.currencies)


def currency_line(ticker: str, tickers: set[str]) -> bool:
    """A ticker that is another of the entity's tickers, perhaps a digit or
    two, and a currency code: OpenFIGI's currency lines of a share on a
    venue (EGLUSD and ASML1USD beside EGL and ASML). Yahoo does not quote
    them under those tickers."""
    head, tail = ticker[:-3], ticker[-3:]
    if tail not in CURRENCIES or not head:
        return False
    return head in tickers or head.rstrip("0123456789") in tickers or head.isdigit()


def listings_of(row: dict, venues: VenueIndex, unmapped: Counter) -> list[dict]:
    """The entity's priceable listings, one per symbol, unmapped codes
    tallied. Currency lines are left out."""
    out: dict[str, dict] = {}
    tickers = {(li.get("ticker") or "").strip().upper() for li in row["listings"]}
    for listing in row["listings"]:
        if currency_line((listing.get("ticker") or "").strip().upper(), tickers):
            continue
        venue = venues.venue_of(listing)
        symbol = symbol_of(listing, venue)
        if symbol is None:
            if listing.get("ticker") and listing.get("ticker") != listing.get("isin"):
                key = ((listing.get("mic") or "").strip().upper()
                       or (listing.get("exchange") or "").strip() or "?")
                unmapped[key] += 1
            continue
        out.setdefault(symbol, {
            "symbol": symbol, "mic": venue["mic"], "venue": venue.get("name"),
            "country": venue.get("country"), "currency": listing.get("currency"),
            "regulated": venue.get("category") == "RMKT",
        })
    return list(out.values())


def home_weights(rows: list[dict], venues: VenueIndex) -> Counter:
    """How many entities have a listing on each venue in their own country:
    a venue many companies call home is a primary market."""
    weights: Counter = Counter()
    for row in rows:
        for listing in row["listings"]:
            venue = venues.venue_of(listing)
            if venue and row.get("country") and venue.get("country") == row["country"]:
                if venue.get("mic"):
                    weights[venue["mic"]] += 1
    return weights


def pick_home(listings: list[dict], country: str | None, weights: Counter,
              shares: dict | None = None) -> dict:
    """The primary listing: in the entity's own country first, on the venue
    most of that country's companies call home on Yahoo, then on a named
    venue (not a composite code's), on a regulated market, and on the venue
    most of the graph's companies call home."""
    shares = shares or {}
    return sorted(listings, key=lambda li: (
        not (country and li["country"] == country), -(shares.get(li["mic"]) or 0),
        li["mic"] is None, not li["regulated"], -weights[li["mic"]], li["symbol"]))[0]


def stats_path(output_path: str) -> str:
    """Where the export's counts go: beside the universe file, never in it,
    because the fetcher takes every entry of that file for a company.

    The counts are how a drop in coverage gets seen. Listed companies with
    no venue we can map never reach the fetcher at all; on 2026-11-21 that
    was 11,513 of 39,387, Mota-Engil among them, and only this run's log
    said so.
    """
    root, _ = os.path.splitext(output_path)
    return f"{root}.stats.json"


def _write_json(path: str, payload: dict) -> None:
    """Replace *path* in one rename, so readers never see half a file."""
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=0)
    os.replace(tmp, path)


def _previous_size(path: str) -> int:
    try:
        with open(path, encoding="utf-8") as fh:
            return len(json.load(fh))
    except (OSError, ValueError):
        return 0


def export_universe(driver, output_path: str) -> dict:  # pylint: disable=too-many-locals
    """Query listed entities and venues, pick each entity's symbols, write
    the JSON. Returns the summary dict (also logged)."""
    with driver.session() as session:
        venues = VenueIndex([dict(r) for r in session.run(FETCH_VENUES)])
        rows = [dict(r) for r in session.run(FETCH_LISTED_ENTITIES)]
    if not venues.priced():
        raise RuntimeError("no venue in the graph has a Yahoo suffix; "
                           "has map_venues run? Keeping the previous universe")
    # Contract winners first — the fetcher starts NEW tickers in file
    # order, and procurement-relevant issuers matter most here.
    rows.sort(key=lambda r: (not r["has_contracts"], r["gmr_id"]))
    weights = home_weights(rows, venues)
    shares = {mic: v.get("home_share") for mic, v in venues.by_mic.items()}

    unmapped: Counter = Counter()
    out: dict[str, dict] = {}
    seen_symbols: set[str] = set()
    skipped_entities = funds = listing_count = home_country = 0
    for row in rows:
        listings = listings_of(row, venues, unmapped)
        if not listings:
            skipped_entities += 1
            continue
        home = pick_home(listings, row.get("country"), weights, shares)
        if home["symbol"] in seen_symbols:
            continue
        seen_symbols.add(home["symbol"])
        out[row["gmr_id"]] = {
            "ticker": home["symbol"], "name": row["name"],
            "listings": [{**li, "home": li is home} for li in listings],
        }
        listing_count += len(listings)
        home_country += bool(row.get("country") and home["country"] == row["country"])
        if row["is_fund"]:
            funds += 1

    previous = _previous_size(output_path)
    if previous > 1000 and len(out) < MIN_KEEP_RATIO * previous:
        raise RuntimeError(f"{len(out)} symbols against {previous} in the previous "
                           "universe; keeping the previous one")
    _write_json(output_path, out)

    summary = {
        "entities": len(rows), "symbols": len(out), "listings": listing_count,
        "home_in_own_country": home_country, "funds": funds,
        "skipped_no_mappable_venue": skipped_entities,
        "unmapped_venues": dict(unmapped.most_common(20)),
    }
    _write_json(stats_path(output_path), summary)
    logger.info("price universe: %d entities → %d symbols (%d listings, %d funds), "
                "%d skipped (no venue Yahoo quotes)",
                summary["entities"], summary["symbols"], listing_count, funds,
                skipped_entities)
    if unmapped:
        logger.info("listing venues without a Yahoo symbol (top 20): %s",
                    summary["unmapped_venues"])
    return summary


def main(argv=None):
    global LAST_SUMMARY  # pylint: disable=global-statement
    parser = argparse.ArgumentParser(
        description="Export graph listings as a Yahoo ticker universe")
    parser.add_argument(
        "--output",
        default=os.environ.get("PRICE_UNIVERSE_PATH",
                               "/edgar-data/prices/universe_graph.json"),
    )
    parser.add_argument(
        "--neo4j-uri", default=os.environ.get("NEO4J_URI",
                                              "bolt://neo4j:7687"))
    parser.add_argument(
        "--neo4j-user", default=os.environ.get("NEO4J_USER", "neo4j"))
    parser.add_argument(
        "--neo4j-password", default=os.environ.get("NEO4J_PASSWORD", ""))
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    driver = GraphDatabase.driver(
        args.neo4j_uri, auth=(args.neo4j_user, args.neo4j_password))
    try:
        summary = export_universe(driver, args.output)
    finally:
        driver.close()
    LAST_SUMMARY = (f"{summary['entities']} listed entities -> "
                    f"{summary['symbols']} symbols ({summary['listings']} listings), "
                    f"{summary['skipped_no_mappable_venue']} skipped "
                    "(no venue Yahoo quotes)")


if __name__ == "__main__":
    sys.exit(main())
