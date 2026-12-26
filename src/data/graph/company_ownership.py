"""A company's ownership, control and group, in one vocabulary.

Read over the company's identity class (its ``SAME_AS`` twins: an LEI record,
a register record, a listed record of one company), each edge reported once
with the source that made it. Edges between twins are not ownership and are
left out.

What a company page shows (docs/ownership-model.md):
  owners       who holds it: ``(holder)-[:OWNS]->(company)``, people included
  holdings     what it holds: ``(company)-[:OWNS]->(other)``
  directors    who sits on its board: ``(:Person)-[:DIRECTS]->``,
               ``(:Company)-[:DIRECTOR_OF]->``, current and former
  board_seats  the boards it sits on itself: ``(company)-[:DIRECTOR_OF]->``
  group        GLEIF's accounting parents (``SUBSIDIARY_OF``, direct or
               ultimate) and the companies that report it as theirs

Sources write their own property names: the registers' FollowTheMoney export
(``load_ftm``, ``registers.lv``) says ``percentage``, ``shares_count``,
``valid_from``; AMF says ``pct_capital``, ``pct_votes``, ``shares``,
``votes``, ``as_of``. The reads below return one set, the canonical one a new
source should write. An annual report's owners' table (info-financière) also
gives every dated stake (``history``) and the page it is printed on (``url``).
"""
from __future__ import annotations

import json
from typing import Any

from src.infofin.index import FILES

#: Rows per list at most; the totals say how many there are.
LIMIT = 500
SUBSIDIARY_LIMIT = 200

#: Twins folded at most (a listed company's class is a few dozen records).
CLASS_LIMIT = 50

def _party(v: str) -> str:
    """The node at ``v`` as a party: what kind, its id, name and country."""
    return (f"{{kind: CASE WHEN {v}:Person THEN 'person' WHEN {v}:InvestmentFund THEN 'fund' "
            f"WHEN {v}:Authority THEN 'authority' ELSE 'company' END, "
            f"id: coalesce({v}.gmr_id, {v}.authority_id), name: {v}.name, "
            f"country: coalesce({v}.country, {v}.nationality)}}")

#: OWNS in the canonical vocabulary, whichever source wrote it.
_STAKE = (
    "{pct_capital: coalesce(r.pct_capital, r.percentage), pct_votes: r.pct_votes, "
    "shares: coalesce(r.shares, r.shares_count), votes: r.votes, "
    "shares_value: r.shares_value, shares_currency: r.shares_currency, role: r.role, "
    "valid_from: toString(r.valid_from), valid_to: toString(r.valid_to), "
    "as_of: toString(r.as_of), current: coalesce(r.current, r.valid_to IS NULL), "
    "source_dataset: r.source_dataset, notice: r.notice, "
    "year_only: r.year_only, stakes: r.stakes, groups: r.groups, file: r.file, page: r.page}"
)

#: DIRECTS / DIRECTOR_OF: a board seat.
_SEAT = (
    "{role: r.role, valid_from: toString(r.valid_from), valid_to: toString(r.valid_to), "
    "current: coalesce(r.current, r.valid_to IS NULL), source_dataset: r.source_dataset}"
)

_ORDER_STAKES = (
    "ORDER BY stake.current DESC, coalesce(stake.pct_capital, stake.pct_votes, -1.0) DESC, "
    "coalesce(toFloat(stake.shares), -1.0) DESC, party.name"
)

CLASS = f"""
CALL () {{
  MATCH (c:Company {{gmr_id: $gid}}) RETURN c
  UNION
  MATCH (c:InvestmentFund {{gmr_id: $gid}}) RETURN c
}}
WITH c LIMIT 1
CALL apoc.path.subgraphNodes(c, {{relationshipFilter: 'SAME_AS', maxLevel: 3,
                                  limit: {CLASS_LIMIT}}}) YIELD node
RETURN c.name AS name, c.country AS country,
       collect(DISTINCT elementId(node)) AS ids,
       [n IN collect(DISTINCT node) WHERE n.gmr_id IS NOT NULL | n.gmr_id] AS gids
"""

OWNERS = f"""
MATCH (m) WHERE elementId(m) IN $ids
MATCH (h)-[r:OWNS]->(m) WHERE NOT elementId(h) IN $ids
WITH {_party("h")} AS party, {_STAKE} AS stake, m.gmr_id AS via
{_ORDER_STAKES}
WITH collect({{party: party, stake: stake, via: via}}) AS rows
RETURN size(rows) AS total, rows[..$limit] AS rows
"""

HOLDINGS = f"""
MATCH (m) WHERE elementId(m) IN $ids
MATCH (m)-[r:OWNS]->(t) WHERE NOT elementId(t) IN $ids
WITH {_party("t")} AS party, {_STAKE} AS stake, m.gmr_id AS via
{_ORDER_STAKES}
WITH collect({{party: party, stake: stake, via: via}}) AS rows
RETURN size(rows) AS total, rows[..$limit] AS rows
"""

DIRECTORS = f"""
MATCH (m) WHERE elementId(m) IN $ids
MATCH (d)-[r:DIRECTS|DIRECTOR_OF]->(m) WHERE NOT elementId(d) IN $ids
WITH {_party("d")} AS party, {_SEAT} AS seat, m.gmr_id AS via
ORDER BY seat.current DESC, seat.valid_from DESC, party.name
WITH collect({{party: party, seat: seat, via: via}}) AS rows
RETURN size(rows) AS total, rows[..$limit] AS rows
"""

BOARD_SEATS = f"""
MATCH (m) WHERE elementId(m) IN $ids
MATCH (m)-[r:DIRECTOR_OF]->(o) WHERE NOT elementId(o) IN $ids
WITH {_party("o")} AS party, {_SEAT} AS seat, m.gmr_id AS via
ORDER BY seat.current DESC, seat.valid_from DESC, party.name
WITH collect({{party: party, seat: seat, via: via}}) AS rows
RETURN size(rows) AS total, rows[..$limit] AS rows
"""

PARENTS = f"""
MATCH (m) WHERE elementId(m) IN $ids
MATCH (m)-[r:SUBSIDIARY_OF]->(p) WHERE NOT elementId(p) IN $ids
WITH {_party("p")} AS party, r.consolidation_type AS consolidation_type
RETURN DISTINCT party, consolidation_type
ORDER BY CASE consolidation_type WHEN 'direct' THEN 0 ELSE 1 END, party.name
"""

SUBSIDIARIES = f"""
MATCH (m) WHERE elementId(m) IN $ids
MATCH (s)-[r:SUBSIDIARY_OF]->(m) WHERE NOT elementId(s) IN $ids
WITH DISTINCT s, r.consolidation_type AS consolidation_type
WITH {_party("s")} AS party, consolidation_type
ORDER BY CASE consolidation_type WHEN 'direct' THEN 0 ELSE 1 END, party.name
WITH collect({{party: party, consolidation_type: consolidation_type}}) AS rows
RETURN size(rows) AS total, rows[..$limit] AS rows
"""

#: What the declared-change history is looked up by: the class's ISINs, and
#: the notices its AMF stakes cite (an issuer the graph does not list).
HISTORY_KEYS = """
MATCH (m) WHERE elementId(m) IN $ids
OPTIONAL MATCH (m)-[:LISTED_AS]->(l:Listing)
OPTIONAL MATCH (m)<-[r:OWNS]-()
RETURN [x IN collect(DISTINCT l.isin) WHERE x IS NOT NULL] AS isins,
       [x IN collect(DISTINCT r.notice) WHERE x IS NOT NULL] AS notices
"""


def report_url(file: str | None, page: int | None) -> str | None:
    """An annual report's PDF on DILA's server, at the page a stake is printed on."""
    if not file:
        return None
    return f"{FILES}{file}" + (f"#page={page}" if page else "")


def _with_history(row: dict[str, Any]) -> dict[str, Any]:
    """An owners' table stake (info-financière) with every dated stake the reports give,
    each linked to its page; ``file``/``page`` become the latest one's ``url``."""
    if not row.get("stake"):
        return row
    stake = dict(row["stake"])
    raw, file, page = stake.pop("stakes", None), stake.pop("file", None), stake.pop("page", None)
    if file:
        stake["url"] = report_url(file, page)
    if raw:
        try:
            dated = json.loads(raw)
        except (TypeError, ValueError):
            dated = []
        stake["history"] = [
            {**{k: d.get(k) for k in ("as_of", "year_only", "shares", "pct_capital", "votes",
                                      "pct_votes")},
             "url": report_url(d.get("file"), d.get("page"))}
            for d in reversed(dated)]
    return {**row, "stake": stake}


def _listed(session, query: str, ids: list[str], limit: int) -> dict[str, Any]:
    row = session.run(query, ids=ids, limit=limit).single()
    return {"total": row["total"], "items": row["rows"]} if row else {"total": 0, "items": []}


def _stakes(listed: dict[str, Any]) -> dict[str, Any]:
    return {**listed, "items": [_with_history(r) for r in listed["items"]]}


def company_ownership(session, gmr_id: str) -> dict[str, Any] | None:
    """Everything the graph holds on who owns, directs and groups this
    company; None if there is no such company."""
    cls = session.run(CLASS, gid=gmr_id).single()
    if cls is None or not cls["ids"]:
        return None
    ids = cls["ids"]
    keys = session.run(HISTORY_KEYS, ids=ids).single()
    return {
        "gmr_id": gmr_id,
        "name": cls["name"],
        "country": cls["country"],
        "records": cls["gids"],
        "owners": _stakes(_listed(session, OWNERS, ids, LIMIT)),
        "holdings": _stakes(_listed(session, HOLDINGS, ids, LIMIT)),
        "directors": _listed(session, DIRECTORS, ids, LIMIT),
        "board_seats": _listed(session, BOARD_SEATS, ids, LIMIT),
        "group": {
            "parents": session.run(PARENTS, ids=ids).data(),
            "subsidiaries": _listed(session, SUBSIDIARIES, ids, SUBSIDIARY_LIMIT),
        },
        "_history_keys": {"isins": keys["isins"] if keys else [],
                          "notices": keys["notices"] if keys else []},
    }
