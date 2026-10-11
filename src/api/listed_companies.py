"""Every listed company, held in memory for the header search.

GET /search runs on every keystroke in the search box, and its first
question is "which listed companies match this?" — by name (contains) or by
ticker (starts with). The graph cannot answer that from an index. A name
index covers all 3.7M companies; the ~121k that are listed are 3% of it, and
nothing on a Company says it is one. So the query read every listing and its
company each time: 605,081 db accesses for "Apple". With the page cache warm
that is ~0.15 s. The shared graph holds a 41G store on NFS behind a 6G cache,
so those pages are evicted between runs, a cold read costs ~50 us, and the
first search after a quiet spell took ~10 s — SEARCH-04's first attempt in
the promote gate, four times in three days (2026-10-09..11).

A bounded name-index lookup was measured and rejected: with 1,000 candidates
it found nothing listed for "bank" and dropped Deutsche Telekom and Lufthansa
for "Deutsche". Listed companies are a small, slow-moving set, so they are
loaded once and refreshed in the background, and a search filters them in
memory with the rules the query had:

  rank 4  name equals q        rank 3  a ticker equals q
  rank 2  name starts with q   rank 1  a ticker starts with q
  rank 0  name contains q
  then shorter names first, then alphabetical, then the order the companies
  first appear in; case is ignored.

A company listed several times appears once, under the first of its
listings that matched, in the graph's own order, with that listing's
exchange and currency. That is what the query showed: it scanned :Listing in
node order and took `collect(l.ticker)[0]`, which made the oldest listing
the answer — usually the primary line, loaded before the backfills added
secondary ones (AT&T shows T, not T-PC; Banimmo BANIMMO.BR, not L8J).

Until the first load completes `search` answers None and the caller asks the
graph, so a fresh process is slow for seconds rather than wrong.
"""
from __future__ import annotations

import heapq
import threading
from dataclasses import dataclass

from loguru import logger

#: How often the directory is reloaded. Listings arrive by backfill, not by
#: the minute; a new one shows up in the search box within this long.
REFRESH_INTERVAL_S = 30 * 60

#: The one read a load makes. Listings first, so rows arrive in listing node
#: order — the order the search query used to pick a company's ticker from.
_QUERY = (
    "MATCH (l:Listing) "
    "MATCH (c:Company)-[:LISTED_AS]->(l) "
    "RETURN c.gmr_id AS gmr_id, c.name AS name, c.country AS country, "
    "  l.ticker AS ticker, l.exchange AS exchange, l.currency AS currency"
)


@dataclass(frozen=True, slots=True)
class _Listing:
    ticker: str
    lower: str
    exchange: str | None
    currency: str | None


@dataclass(frozen=True, slots=True)
class _Company:
    gmr_id: str
    name: str
    lower: str
    country: str | None
    #: In the order the graph returned them: a match picks the first.
    listings: tuple[_Listing, ...]


def _rank(company: _Company, listing: _Listing, q: str) -> int:
    if company.lower == q:
        return 4
    if listing.lower == q:
        return 3
    if company.lower.startswith(q):
        return 2
    if listing.lower.startswith(q):
        return 1
    return 0


def _build(rows: list[dict]) -> tuple[_Company, ...]:
    by_id: dict[str, dict] = {}
    for row in rows:
        gmr_id = row.get("gmr_id")
        if not gmr_id:
            continue
        entry = by_id.setdefault(gmr_id, {
            "name": row.get("name") or "", "country": row.get("country"), "listings": []})
        ticker = row.get("ticker") or ""
        entry["listings"].append(_Listing(ticker, ticker.lower(), row.get("exchange"),
                                          row.get("currency")))
    return tuple(
        _Company(gmr_id, e["name"], e["name"].lower(), e["country"], tuple(e["listings"]))
        for gmr_id, e in by_id.items()
    )


class ListedCompanies:
    """The listed companies, searchable without touching the graph."""

    def __init__(self) -> None:
        # Replaced whole on each load, never mutated: a search reads one
        # consistent copy while a refresh builds the next.
        self._companies: tuple[_Company, ...] | None = None

    def refresh(self, neo4j) -> int:
        """Reload from the graph. Returns how many listed companies there are.

        Raises on a failed read and leaves the previous copy in place.
        """
        with neo4j.session() as session:
            rows = session.run(_QUERY).data()
        self._companies = _build(rows)
        return len(self._companies)

    def keep_fresh(self, neo4j, interval_s: float = REFRESH_INTERVAL_S,
                   stop: threading.Event | None = None) -> None:
        """Load now and every ``interval_s`` until ``stop`` is set.

        Meant for a daemon thread. A failed load is logged and retried on the
        next tick; it never ends the loop.
        """
        stop = stop or threading.Event()
        while True:
            try:
                count = self.refresh(neo4j)
                logger.info("listed companies loaded for the header search: {}", count)
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("listed companies not refreshed: {}", exc)
            if stop.wait(interval_s):
                return

    def search(self, q: str, limit: int) -> list[dict] | None:
        """Listed companies matching ``q``, best first, as /search rows.

        None before the first load: the caller asks the graph instead,
        because an empty list would claim no listed company matches.
        """
        companies = self._companies
        if companies is None:
            return None
        q = q.lower()
        ranked = []
        # Ties (two companies with the same name) keep the order the
        # companies first appeared in, which is the order the query left
        # them in.
        for position, company in enumerate(companies):
            if q in company.lower:
                matched = company.listings
            else:
                matched = tuple(li for li in company.listings if li.lower.startswith(q))
                if not matched:
                    continue
            rank = max(_rank(company, li, q) for li in matched)
            ranked.append((-rank, len(company.name), company.name, position,
                           company, matched[0]))
        best = heapq.nsmallest(limit, ranked, key=lambda r: r[:4])
        return [{
            "gmr_id": company.gmr_id, "name": company.name, "country": company.country,
            "ticker": listing.ticker or None, "exchange": listing.exchange,
            "currency": listing.currency, "is_active": True, "rank": -neg_rank,
        } for neg_rank, _, _, _, company, listing in best]
