"""What a contract page can say beyond the notice it restates.

A contract page used to hold the notice's facts and little else: 74 words
at the median as Googlebot received it (2026-12-24), and Search Console
left most such pages "crawled, currently not indexed". The same facts are
on TED and on every site that mirrors it. What only the graph knows is the
contract's place among the others:

- **the pair**: what this buyer has awarded this supplier, before and
  after this contract (count, value, years, the most recent ones);
- **the supplier**: the public contracts it won and from whom (its main
  buyers by number of contracts);
- **the sector**: the buyer's other contracts for the same kind of work
  (the CPV division, the code's first two digits) and how many suppliers
  shared them;
The CPV code is answered with its division; the page names the division
(prod holds no :CPV nodes to read a label from, 2026-12-25).

One read, three subqueries over the buyer's and the supplier's contracts,
each across the entity's identity class (its :SAME_AS records), as the
company and authority pages count. Counted as every total on the site
counts: one canonical node
per underlying contract, values the totals trust (``_value_quality``). At
most 78,656 contracts for one buyer and 20,061 for one supplier on prod
(search.entity_figures, 2026-12-25); the 99th percentiles are 737 and
1,436. Profiled on prod it took about 1 s for a typical contract and
2.7 s for one of the largest buyer's (where Abbott's records, followed
across the class, hold 52 contracts with one hospital, against none for
the single record); the endpoint caches the answer.
"""
from __future__ import annotations

from neo4j import Query

from ...api.lang import authority_name_expr, contract_title_expr
from ..contract_ids import oj_s_references
from ._value_quality import canonical_predicate, trusted_value
from .contract_twins import ANCHOR_CLAUSE
from .identity import SAME_AS

#: Rows a list on the page shows.
PAIR_ITEMS = 10
SECTOR_ITEMS = 5
TOP_BUYERS = 5

#: Seconds the read may take. One of the largest buyer's took 2.7 s on
#: prod; the page renders without these sections rather than wait.
CONTEXT_TIMEOUT_S = 10

_FIND = (
    "CALL () { "
    "  MATCH (ct:Contract) WHERE ct.ted_notice_id IN $nids RETURN ct "
    "  UNION "
    "  MATCH (n:Notice)-[:NOTICE_OF]->(ct:Contract) WHERE n.ted_notice_id IN $nids RETURN ct "
    "  UNION "
    "  MATCH (ct:Contract) WHERE ct.contract_key IN $nids RETURN ct "
    "} "
    "WITH ct LIMIT 1 "
)


def _item(row: str, lang: str | None) -> str:
    """A contract row of a list, from ``row`` = [contract, trusted value]."""
    return ("{ted_notice_id: " + row + "[0].ted_notice_id, contract_key: " + row
            + "[0].contract_key, title: " + contract_title_expr(row + "[0]", lang)
            + ", award_date: " + row + "[0].publication_date, value_eur: " + row + "[1]")


def _members(node: str, out: str) -> str:
    """A subquery binding ``out`` to the list of ``node``'s identity class
    (itself included; empty when ``node`` is null), as identity_class
    walks it."""
    return (
        f"CALL ({node}) {{ "
        f"  WITH {node} WHERE {node} IS NOT NULL "
        f"  CALL apoc.path.subgraphNodes({node}, {{relationshipFilter: '{SAME_AS}', "
        "maxLevel: -1}) YIELD node "
        f"  RETURN collect(node) AS {out} "
        "} "
    )


def context_query(lang: str | None) -> str:
    """The read, for one language (``lang`` has passed safe_lang)."""
    canonical = canonical_predicate("o")
    value = trusted_value("o")
    return (
        _FIND + ANCHOR_CLAUSE
        + "MATCH (a:Authority)-[:AWARDED]->(ct) "
        "WITH ct, a LIMIT 1 "
        "OPTIONAL MATCH (ct)-[:AWARDED_TO]->(s:Company) "
        "WITH ct, a, head(collect(s)) AS s, left(coalesce(ct.cpv, ''), 2) AS division "
        # Across each identity class, as the company and authority pages
        # count, so the figures here are the figures there.
        + _members("a", "buyers") + _members("s", "suppliers")
        # The buyer and the supplier: every other contract between them.
        + "CALL (ct, buyers, suppliers) { "
        "  UNWIND buyers AS b UNWIND suppliers AS w "
        "  MATCH (b)-[:AWARDED]->(o:Contract)-[:AWARDED_TO]->(w) "
        f"  WHERE o <> ct AND {canonical} "
        f"  WITH DISTINCT o WITH o, {value} AS v ORDER BY o.publication_date DESC "
        "  WITH count(o) AS n, sum(coalesce(v, 0)) AS total, "
        "       min(o.publication_date) AS first, max(o.publication_date) AS last, "
        "       collect([o, v]) AS rows "
        "  RETURN {contracts: n, value_eur: total, first: first, last: last, "
        f"          items: [r IN rows[..$pair_items] | {_item('r', lang)}}}]}} AS pair "
        "} "
        # The supplier: what it won (each contract once, however many
        # records or buyers lead to it), and from whom.
        "CALL (suppliers) { "
        "  UNWIND suppliers AS w "
        "  MATCH (w)<-[:AWARDED_TO]-(o:Contract) "
        f"  WHERE {canonical} "
        "  WITH DISTINCT o "
        f"  WITH count(o) AS total, sum(coalesce({value}, 0)) AS value, collect(o) AS won "
        "  CALL (won) { "
        "    UNWIND won AS o "
        "    MATCH (o)<-[:AWARDED]-(b:Authority) "
        f"    WITH b, count(o) AS n, sum(coalesce({value}, 0)) AS v "
        "    ORDER BY n DESC, v DESC, b.authority_id "
        "    RETURN collect({authority_id: b.authority_id, "
        f"      name: {authority_name_expr('b', lang)}, contracts: n, value_eur: v}}) AS awarded "
        "  } "
        "  RETURN {contracts: total, value_eur: value, buyers: size(awarded), "
        "          top_buyers: awarded[..$top_buyers]} AS supplier "
        "} "
        # The sector: the buyer's other contracts in the same CPV division.
        "CALL (ct, buyers, division) { "
        "  UNWIND buyers AS b "
        "  MATCH (b)-[:AWARDED]->(o:Contract) "
        f"  WHERE division <> '' AND o <> ct AND o.cpv STARTS WITH division AND {canonical} "
        "  WITH DISTINCT o "
        f"  WITH o, {value} AS v, "
        "       head([(o)-[:AWARDED_TO]->(x:Company) | x {.gmr_id, .name}]) AS winner "
        "  ORDER BY o.publication_date DESC "
        "  WITH count(o) AS n, sum(coalesce(v, 0)) AS total, "
        "       collect(DISTINCT winner.gmr_id) AS winners, collect([o, v, winner]) AS rows "
        "  RETURN {contracts: n, value_eur: total, suppliers: size(winners), "
        f"          items: [r IN rows[..$sector_items] | {_item('r', lang)}, "
        "            supplier: r[2]}]} AS sector "
        "} "
        "RETURN ct.ted_notice_id AS ted_notice_id, ct.contract_key AS contract_key, "
        "  ct.cpv AS cpv, division, "
        f"  a {{.authority_id, name: {authority_name_expr('a', lang)}}} AS buyer, "
        "  CASE WHEN s IS NULL THEN null ELSE s {.gmr_id, .name, .country} END AS supplier_node, "
        "  pair, supplier, sector"
    )


def _money(v) -> float | None:
    return round(float(v), 2) if v is not None else None


def _rows(items) -> list[dict]:
    out = []
    for i in items or []:
        row = {k: i.get(k) for k in ("ted_notice_id", "contract_key", "title", "award_date")}
        row["value_eur"] = _money(i.get("value_eur"))
        if "supplier" in i:
            row["supplier"] = i.get("supplier")
        out.append(row)
    return out


def shape(row) -> dict:
    """The record as the API answers it."""
    pair, supplier, sector = row["pair"] or {}, row["supplier"] or {}, row["sector"] or {}
    node = row["supplier_node"]
    return {
        "ted_notice_id": row["ted_notice_id"],
        "contract_key": row["contract_key"],
        "cpv": {"code": row["cpv"], "division": row["division"] or None},
        "buyer": row["buyer"],
        "supplier": None if node is None else {
            **node,
            "contracts": int(supplier.get("contracts") or 0),
            "value_eur": _money(supplier.get("value_eur")),
            "buyers": int(supplier.get("buyers") or 0),
            "top_buyers": [{**b, "value_eur": _money(b.get("value_eur"))}
                           for b in supplier.get("top_buyers") or []],
        },
        "pair": {
            "contracts": int(pair.get("contracts") or 0),
            "value_eur": _money(pair.get("value_eur")),
            "first": pair.get("first"),
            "last": pair.get("last"),
            "items": _rows(pair.get("items")),
        },
        "sector": {
            "contracts": int(sector.get("contracts") or 0),
            "value_eur": _money(sector.get("value_eur")),
            "suppliers": int(sector.get("suppliers") or 0),
            "items": _rows(sector.get("items")),
        },
    }


def read_context(neo4j, notice_id: str, lang: str | None) -> dict | None:
    """The context of the contract ``notice_id`` names, or None.

    Resolved as get_contract_detail resolves an id, a publication number
    stored only under its OJ S reference included. ``lang`` has passed
    safe_lang.
    """
    query = Query(context_query(lang), timeout=CONTEXT_TIMEOUT_S)
    sizes = {"pair_items": PAIR_ITEMS, "sector_items": SECTOR_ITEMS, "top_buyers": TOP_BUYERS}
    with neo4j.session() as session:
        row = session.run(query, nids=[notice_id], **sizes).single()
        if not row and (refs := oj_s_references(notice_id)):
            row = session.run(query, nids=refs, **sizes).single()
    return shape(row) if row else None
