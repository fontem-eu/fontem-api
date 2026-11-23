"""The company side of a public body that is also a company.

The consolidator asserts SAME_AS between a :Company and an :Authority that
are one body (``exact_name_country_company_authority``), and the owner's
model is that the class is then an authority: the company page sends its
reader to the authority's page (fontem/gitops#765, fontem-web#836). That
page read only the buying side, so a body that mostly sells showed what
it bought and hid what it won: Swietelsky Rail CZ won 42 contracts and
bought 2, and its page listed the 2. This module reads the company side
of the class for the authority's page:

  companies         the class's :Company records, most wins first
  contracts won     award notices naming any of them as a winner, each
                    contract once, with the company page's canonical
                    count and trusted value sum, so both pages agree
  recovery fund     the EU Recovery Fund rows filed by any of them
  listings          their stock-market listings
  owners, holdings  OWNS (national registers) and SUBSIDIARY_OF (GLEIF)
                    in both directions, the class's own records left out

Every read is seeded by the authority's identity class (a BFS over
SAME_AS, as big as the class) and then by gmr_id, an index seek, so the
cost is the class's own edges and nothing global. An authority with no
company in its class -- nearly all of them -- costs the BFS alone.
"""
from __future__ import annotations

from ._value_quality import canonical_count, trusted_value_sum
from .identity import identity_class

#: Owners and holdings listed per side; ``count`` says how many there are.
OWNERSHIP_LIMIT = 20

#: Listings shown. A company has one or two; the cap only bounds a bad row.
LISTING_LIMIT = 10

# The degree of AWARDED_TO with no label on the far end is read from the
# node's degree store, so ordering by it costs nothing per member.
_MEMBERS = identity_class("Authority", "authority_id", param="aid") + (
    "WITH me WHERE me:Company AND me.gmr_id IS NOT NULL "
    "RETURN me.gmr_id AS gmr_id, me.name AS name, me.country AS country "
    "ORDER BY COUNT { (me)<-[:AWARDED_TO]-() } DESC, gmr_id"
)

# DISTINCT before the aggregates: a contract awarded to two of the twins
# (Swietelsky Rail CZ is two company records, one misspelt) is one
# contract, and canonical_count / trusted_value_sum add up rows.
_WON = (
    "UNWIND $gids AS gid "
    "MATCH (c:Company {gmr_id: gid}) "
    "MATCH (ct:Contract)-[:AWARDED_TO]->(c) "
    "WITH DISTINCT ct "
    f"RETURN {trusted_value_sum('ct')} AS total, {canonical_count('ct')} AS cnt"
)

# One row per recipient line of the Scoreboard's top-100 export; two rows
# filed by one body are two lines (two national ids), so they add up.
_RECOVERY_FUND = (
    "UNWIND $gids AS gid "
    "MATCH (:Company {gmr_id: gid})<-[:FILED_BY]-(d:Disclosure {system: 'eu-rrf'}) "
    "WITH DISTINCT d "
    "RETURN d.disclosure_id AS disclosure_id, d.detail_amount_eur AS eur, "
    "  d.detail_country AS country, d.detail_snapshot_date AS snapshot_date, "
    "  coalesce(d.detail_measures, []) AS measures "
    "ORDER BY eur DESC, disclosure_id"
)

_LISTINGS = (
    "UNWIND $gids AS gid "
    "MATCH (:Company {gmr_id: gid})-[:LISTED_AS]->(l:Listing) "
    "WITH DISTINCT l WHERE l.ticker IS NOT NULL "
    "RETURN l.ticker AS ticker, l.exchange AS exchange, l.currency AS currency, "
    "  l.active AS active "
    "ORDER BY coalesce(l.active, false) DESC, ticker LIMIT $limit"
)

# `relation` says what the tie is: 'shares' for a register shareholding
# (OWNS), 'direct' / 'ultimate' for a GLEIF consolidation (SUBSIDIARY_OF).
_OWNERSHIP = (
    "UNWIND $gids AS gid "
    "MATCH (c:Company {gmr_id: gid}) "
    "CALL (c) { "
    "  MATCH (o:Company)-[:OWNS]->(c) "
    "  RETURN o, 'owner' AS side, 'shares' AS relation "
    "  UNION ALL "
    "  MATCH (c)-[r:SUBSIDIARY_OF]->(o:Company) "
    "  RETURN o, 'owner' AS side, coalesce(r.consolidation_type, 'direct') AS relation "
    "  UNION ALL "
    "  MATCH (c)-[:OWNS]->(o:Company) "
    "  RETURN o, 'holding' AS side, 'shares' AS relation "
    "  UNION ALL "
    "  MATCH (o:Company)-[r:SUBSIDIARY_OF]->(c) "
    "  RETURN o, 'holding' AS side, coalesce(r.consolidation_type, 'direct') AS relation "
    "} "
    "WITH side, o, collect(DISTINCT relation) AS relations "
    "WHERE NOT o.gmr_id IN $gids "
    "WITH side, o, relations ORDER BY o.name, o.gmr_id "
    "RETURN side, count(o) AS count, "
    "  collect({gmr_id: o.gmr_id, name: o.name, country: o.country, "
    "           relations: relations})[..$limit] AS items"
)


def _recovery_fund(rows: list[dict]) -> dict | None:
    if not rows:
        return None
    return {
        "total_eur": round(sum(r.get("eur") or 0 for r in rows), 2),
        "snapshot_date": max((r["snapshot_date"] for r in rows if r.get("snapshot_date")),
                             default=None),
        "disclosures": rows,
    }


def _side(row: dict | None) -> dict:
    return {"count": row["count"], "items": row["items"]} if row else {"count": 0, "items": []}


def company_side(session, authority_id: str) -> dict | None:
    """What the authority's company twins did, or None when it has none.

    ``gmr_id`` is the twin with the most wins: the company endpoints walk
    the same class from any member, so it is the id to ask them with.
    """
    companies = session.run(_MEMBERS, aid=authority_id).data()
    if not companies:
        return None
    gids = [c["gmr_id"] for c in companies]
    won = session.run(_WON, gids=gids).single()
    recovery = session.run(_RECOVERY_FUND, gids=gids).data()
    listings = session.run(_LISTINGS, gids=gids, limit=LISTING_LIMIT).data()
    ownership = {row["side"]: row for row in
                 session.run(_OWNERSHIP, gids=gids, limit=OWNERSHIP_LIMIT).data()}
    return {
        "gmr_id": gids[0],
        "companies": companies,
        "contract_count": (won["cnt"] if won else 0) or 0,
        "total_contract_value_eur": (won["total"] if won else 0) or 0,
        "recovery_fund": _recovery_fund(recovery),
        "listings": listings,
        "owners": _side(ownership.get("owner")),
        "holdings": _side(ownership.get("holding")),
    }
