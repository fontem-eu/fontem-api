"""
Country Recovery Fund Recipients API Router
==========================================
Who received the most money from the EU's Recovery and Resilience Facility
in one member state: the hundred largest final recipients the member state
reports to the Commission's Scoreboard (``load_rrf_recipients``), with what
else the graph knows about each of them, so a claim about a recipient can
be checked against its other public money.

Each recipient is a ``(:Disclosure {system: 'eu-rrf'})-[:FILED_BY]->(:Company)``.
A recipient is read as its whole identity class (``:SAME_AS``, both labels),
so a ministry the RRF list names as a company and TED knows as a contracting
authority is one body here:

  public body       the class holds an ``:Authority``: the recipient also
                    publishes procurement notices in TED
  ted_awards_won    TED award notices naming a member of the class as a winner
  ted_notices       TED award notices a public-body member published as buyer
  cohesion          EU cohesion projects (Kohesio, ``system: 'eu-cohesion'``)
                    a member of the class benefits from

Notices are counted, never summed: a TED ``:Contract`` is one notice, and a
modification restates the whole value, so a sum would double-count. Only TED
contracts count here (``source`` unset); a national register's contracts
(Portugal's BASE) are not TED notices.

Amounts are what the 100 largest recipients of the newest export received,
not the whole plan, and an older export's recipients are not listed:
``plan_total_eur`` is the export's own total for those rows, which the
data-quality checks hold the graph to. The list changes when a member state
updates it, about twice a year; answers are cached for hours.
"""
from __future__ import annotations

import functools
from typing import Any

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException

from src.api.agent_tools import agent_tool
from src.api.routers.countries import MEMBER_STATES, _cached, _normalise, iso2
from src.data.graph.neo4j_client import Neo4jClient
from src.etl.registry import discover

router = APIRouter(prefix="/countries", tags=["countries"])

#: The loaders whose published sources this answer rests on.
PRODUCERS = ("load_rrf_recipients", "load_ted_contracts")

#: How many recipients the headline share is about.
TOP_SHARE = 10

_RECIPIENTS = """
MATCH (d:Disclosure {system: 'eu-rrf'})
WHERE d.detail_country = $code
MATCH (d)-[:FILED_BY]->(c:Company)
CALL apoc.path.subgraphNodes(c, {relationshipFilter: 'SAME_AS', maxLevel: -1})
  YIELD node AS m
WITH d, c, collect(DISTINCT m) AS cls
WITH d, c, cls, [x IN cls WHERE x:Authority] AS auths,
     [x IN cls WHERE x:Company AND x.lei IS NOT NULL | x.name] AS lei_names
RETURN d.disclosure_id AS disclosure_id, d.detail_amount_eur AS eur,
       d.detail_snapshot_date AS snapshot_date,
       d.detail_plan_total_eur AS plan_total_eur,
       d.detail_plan_recipients AS plan_recipients,
       c.gmr_id AS gmr_id,
       coalesce(lei_names[0], c.name, d.detail_recipient_names[0]) AS name,
       [a IN auths | a.authority_id][0] AS authority_id,
       reduce(n = 0, x IN cls |
              n + COUNT { (x)<-[:AWARDED_TO]-(k:Contract) WHERE k.source IS NULL }) AS ted_awards_won,
       reduce(n = 0, a IN auths |
              n + COUNT { (a)-[:AWARDED]->(k:Contract) WHERE k.source IS NULL }) AS ted_notices,
       reduce(n = 0, x IN cls |
              n + COUNT { (x)<-[:FILED_BY]-(:Disclosure {system: 'eu-cohesion'}) }) AS cohesion
ORDER BY eur DESC, name
"""

_NOT_FOUND = {"description": "not a member state, or no RRF recipients loaded for it"}


@functools.lru_cache(maxsize=1)
def sources() -> tuple[dict, ...]:
    """The published sources, as the loaders themselves declare them."""
    by_producer = {d.producer: d for d in discover()}
    return tuple(ref for p in PRODUCERS if p in by_producer
                 for ref in by_producer[p].references)


def _bucket(rows: list[dict], test) -> dict[str, Any]:
    picked = [r for r in rows if test(r)]
    return {"recipients": len(picked), "eur": round(sum(r["eur"] for r in picked), 2)}


def newest_export(rows: list[dict]) -> list[dict]:
    """The rows of the member state's newest export, one per disclosure.

    The loader never retires a recipient that fell out of a later top 100:
    it keeps its older snapshot date, so the newest export is the unit here,
    as in the data-quality checks. And a disclosure filed by two companies
    (a body renamed between exports) comes back once per company; the first
    row, the one the query ranks first, stands for it."""
    latest = max((r["snapshot_date"] for r in rows if r["snapshot_date"]), default=None)
    seen: set[str] = set()
    newest = []
    for row in rows:
        if row["snapshot_date"] != latest or row["disclosure_id"] in seen:
            continue
        seen.add(row["disclosure_id"])
        newest.append(row)
    return newest


def summarise(code: str, rows: list[dict]) -> dict[str, Any]:
    """The recipients of one member state, largest first, and what they share."""
    rows = newest_export(rows)
    total = sum(r["eur"] or 0 for r in rows)
    recipients = []
    for rank, row in enumerate(rows, start=1):
        eur = row["eur"] or 0
        recipients.append({
            "rank": rank, "gmr_id": row["gmr_id"], "authority_id": row["authority_id"],
            "name": row["name"], "eur": round(eur, 2),
            "share": round(eur / total, 4) if total else None,
            "ted_awards_won": row["ted_awards_won"], "ted_notices": row["ted_notices"],
            "cohesion": row["cohesion"],
        })
    first = rows[0] if rows else {}
    top = sum(r["eur"] for r in recipients[:TOP_SHARE])
    return {
        "code": code, "iso2": iso2(code),
        "snapshot_date": max((r["snapshot_date"] for r in rows if r["snapshot_date"]),
                             default=None),
        "recipients_count": len(recipients),
        "total_eur": round(total, 2),
        "plan_total_eur": first.get("plan_total_eur"),
        "top_share": {"recipients": min(TOP_SHARE, len(recipients)),
                      "share": round(top / total, 4) if total else None},
        "public_bodies": _bucket(recipients, lambda r: r["authority_id"] is not None),
        "ted_winners": _bucket(recipients, lambda r: r["ted_awards_won"] > 0),
        "ted_buyers": _bucket(recipients, lambda r: r["ted_notices"] > 0),
        "cohesion": _bucket(recipients, lambda r: r["cohesion"] > 0),
        "recipients": recipients,
        "sources": list(sources()),
    }


@router.get(
    "/{code}/rrf-recipients",
    responses={404: _NOT_FOUND, 422: {"description": "the country code is not alpha-3"}},
    openapi_extra=agent_tool(
        name="country_rrf_recipients",
        when=("the user asks who received the most EU Recovery and Resilience Facility "
              "(recovery fund, NextGenerationEU, PNRR, PRR) money in a member state, how "
              "concentrated it is, or whether those recipients also win public contracts "
              "or cohesion funding"),
        group="contracts"),
)
@inject
def country_rrf_recipients(code: str, *, neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """The largest final recipients of Recovery and Resilience Facility money
    in one member state, largest first: euros and share of what the listed
    recipients received, whether the recipient is a public body (it also
    publishes TED notices as a contracting authority), how many TED award
    notices name it as a winner or it published as a buyer, and its EU
    cohesion projects. Totals per kind of recipient. Amounts in euros; the
    Scoreboard lists the 100 largest recipients only."""
    code = _normalise(code)
    if code not in MEMBER_STATES:
        raise HTTPException(status_code=404, detail="the Recovery Fund lists member states only")

    def compute():
        with neo4j.session() as session:
            rows = session.run(_RECIPIENTS, code=code).data()
        if not rows:
            raise HTTPException(status_code=404,
                                detail="no Recovery Fund recipients loaded for this country")
        return summarise(code, rows)
    return _cached(("rrf-recipients", code), compute)
