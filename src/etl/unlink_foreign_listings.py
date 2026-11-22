"""Withdraw companies' links to listings of other issuers' instruments.

load_openfigi listed companies on instruments that are not theirs. It read
ISINs back from the graph, where the ticker-keyed Listings (before
fontem-neo4j-sink#281) had attached them to whichever company wrote last,
and asked OpenFIGI about them: OpenFIGI answered with every venue of the
instrument, and each became a Listing of the wrong company (Bouygues on Big
Yellow's B9Y, Costain on Costco's COST, Aperam on Artisan Partners' APAM).
On prod 16,170 such links contradicted GLEIF on 2026-11-22. load_openfigi
no longer asks about an ISIN GLEIF assigns to another issuer; this job takes
back the links it made before.

A company's link to a Listing is withdrawn (one UnlinkListing) when

- the Listing has an ISIN and a ticker of its own. A Listing whose ticker is
  its ISIN is a FIRDS record, whose issuer the venue reported itself; where
  FIRDS and GLEIF disagree it is mostly parent against subsidiary (UniCredit
  S.p.A. for UniCredit Bank GmbH's certificates) or umbrella fund against
  sub-fund, and FIRDS is the more specific, so those are left alone;
- the company has an LEI, GLEIF's ISIN-to-LEI file assigns the ISIN to
  issuers, and the company's LEI is not one of them;
- a company holding one of those LEIs is linked to the same Listing: the
  issuer keeps its listing. With ``--include-unowned`` the link goes even
  when no such company is linked.

Everything else is counted by outcome. ``--report PATH`` writes each
contradicting link the run leaves standing (JSON lines) for review, and
``--dry-run`` emits nothing. A re-run emits only for links still in the
graph.

Usage::

    python -m src.etl.unlink_foreign_listings --dry-run --report /tmp/unowned.jsonl
    python -m src.etl.unlink_foreign_listings
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import uuid
from collections import Counter

from fontem_event_schemas import builders
from fontem_events import EventLog
from neo4j import GraphDatabase

from src.etl import _gleif_isin_bulk
from src.etl.dry_run_log import DryRunEventLog
# The IRI base other loaders write; reused rather than spelled again.
from src.etl.load_ftm import _IRI as IRI_BASE

logger = logging.getLogger(__name__)

PRODUCER = "unlink_foreign_listings"

# The run's one-line outcome; src.etl._run_wrapper copies it into etl_run.
LAST_SUMMARY: str | None = None

_ISINS = """
MATCH (l:Listing)
WHERE l.isin IS NOT NULL AND l.isin <> '' AND l.ticker <> l.isin
RETURN DISTINCT l.isin AS isin
"""

_LINKS = """
MATCH (l:Listing)
WHERE l.isin IS NOT NULL AND l.isin <> '' AND l.ticker <> l.isin
MATCH (c)-[:LISTED_AS]->(l)
WHERE c:Company OR c:InvestmentFund
RETURN l.ticker AS ticker, l.venue AS venue, l.mic AS mic, l.isin AS isin,
       collect({gmr_id: c.gmr_id, lei: c.lei, name: c.name}) AS holders
"""


def verdicts(listing: dict, owners: dict[str, frozenset[str]],
             include_unowned: bool = False) -> list[tuple[dict, str]]:
    """(holder, outcome) for each company linked to the Listing. Outcome
    'unlink' withdraws the link; anything else names why it stays."""
    isin_owners = owners.get(listing["isin"])
    out = []
    for holder in listing["holders"]:
        if not isin_owners:
            out.append((holder, "isin_unknown_to_gleif"))
        elif not holder.get("lei"):
            out.append((holder, "company_has_no_lei"))
        elif holder["lei"] in isin_owners:
            out.append((holder, "owner"))
        elif include_unowned or any(h.get("lei") in isin_owners
                                    for h in listing["holders"]):
            out.append((holder, "unlink"))
        else:
            out.append((holder, "owner_not_on_listing"))
    return out


def unlink_payload(listing: dict, holder: dict,
                   owners: dict[str, frozenset[str]]) -> dict:
    """The UnlinkListing naming the Listing as its upsert did: the venue
    is its MIC when the node keeps it as one, else an exchange code."""
    venue = listing["venue"] or ""
    by_mic = bool(venue) and listing.get("mic") == venue
    return builders.unlink_listing(
        ticker=listing["ticker"], company_gmr_id=holder["gmr_id"],
        mic=venue if by_mic else None,
        exchange=venue if venue and not by_mic else None,
        isin=listing["isin"], owner_leis=sorted(owners[listing["isin"]]))


def unlink(driver, log, owners: dict[str, frozenset[str]], *,  # pylint: disable=too-many-arguments
           include_unowned: bool = False, report=None,
           batch_size: int = 1000) -> Counter:
    """Emit the unlinks; returns counts by outcome."""
    counts: Counter = Counter()
    pending: list[tuple[str, dict]] = []

    def flush():
        if not pending:
            return
        with log.batch(uuid.uuid4(), producer=PRODUCER) as emit:
            for ticker, payload in pending:
                emit.upsert("UnlinkListing", iri=f"{IRI_BASE}Listing/{ticker}",
                            domain="listing", payload=payload)
        pending.clear()

    with driver.session() as session:
        for record in session.run(_LINKS):
            listing = dict(record)
            for holder, outcome in verdicts(listing, owners, include_unowned):
                counts[outcome] += 1
                if outcome == "unlink":
                    pending.append((listing["ticker"],
                                    unlink_payload(listing, holder, owners)))
                elif outcome == "owner_not_on_listing" and report is not None:
                    report.write(json.dumps({
                        "ticker": listing["ticker"], "venue": listing["venue"],
                        "isin": listing["isin"], "gmr_id": holder["gmr_id"],
                        "name": holder.get("name"), "lei": holder["lei"],
                        "isin_owner_leis": sorted(owners[listing["isin"]]),
                    }) + "\n")
            if len(pending) >= batch_size:
                flush()
    flush()
    return counts


def main(argv=None) -> int:
    """CLI entry point."""
    global LAST_SUMMARY  # pylint: disable=global-statement
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true",
                        help="count what would be unlinked; emit nothing")
    parser.add_argument("--include-unowned", action="store_true",
                        help="unlink even when the ISIN's issuer is not on the listing")
    parser.add_argument("--report", default=None,
                        help="write the contradicting links left standing here (JSON lines)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    driver = GraphDatabase.driver(
        os.environ.get("NEO4J_URI", "bolt://neo4j:7687"),
        auth=(os.environ.get("NEO4J_USER", "neo4j"), os.environ.get("NEO4J_PASSWORD", "")))
    log = DryRunEventLog() if args.dry_run else EventLog.from_env()
    report = open(args.report, "w", encoding="utf-8") if args.report else None  # pylint: disable=consider-using-with
    try:
        with driver.session() as session:
            isins = {r["isin"] for r in session.run(_ISINS)}
        owners = _gleif_isin_bulk.load_isin_owners(isins)
        counts = unlink(driver, log, owners, include_unowned=args.include_unowned,
                        report=report)
    finally:
        driver.close()
        log.close()
        if report is not None:
            report.close()
    LAST_SUMMARY = (f"{counts['unlink']} links unlinked, "
                    f"{counts['owner_not_on_listing']} contradicting left for review"
                    + (" (dry run)" if args.dry_run else ""))
    logger.info("done: %s — %s", LAST_SUMMARY, dict(counts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
