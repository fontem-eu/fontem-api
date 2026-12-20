"""Which Wikidata item an entity is, from the consolidator's HAS_WIKI edge.

The consolidator links an entity to its Wikidata item when one holds the
entity's register number. A TED supplier rarely carries a register number,
but its registry twin often does, so a twin one SAME_AS hop away is asked
too, the entity's own link first. One hop, not two: a node with 243 SAME_AS
edges cost 77k db hits at two hops (prod, 2026-10-11).
"""
from __future__ import annotations

#: label -> the property that keys it. Interpolated into Cypher, so only
#: these labels ever reach a query.
_KEYS = {"Company": "gmr_id", "Authority": "authority_id", "Lobbyist": "disclosure_id",
         "InvestmentFund": "gmr_id"}


def linked_qid(session, label: str, entity_id: str) -> str | None:
    """The QID of the entity's Wikidata item, or None."""
    key = _KEYS[label]
    record = session.run(
        f"MATCH (e:{label} {{{key}: $id}}) "
        f"OPTIONAL MATCH p = (e)-[:SAME_AS*0..1]-(:{label})-[:HAS_WIKI]->(w:WikidataItem) "
        "WITH w, length(p) AS hops ORDER BY hops ASC LIMIT 1 "
        "RETURN w.qid AS qid",
        id=entity_id,
    ).single()
    return record.get("qid") if record else None
