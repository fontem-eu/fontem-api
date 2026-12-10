"""
Company Ownership API Router
============================
Who owns, directs and groups one company, and what it owns, as far as the
graph knows: people included (the national registers name them; the owner's
decisions of 2026-11-25 and 2026-12-10), with each link's source.

One vocabulary whatever the source wrote (docs/ownership-model.md):
  owners / holdings   ``OWNS``: pct_capital, pct_votes, shares, votes,
                      shares_value, shares_currency, role, valid_from,
                      valid_to, as_of, current, source_dataset, notice
  directors /         ``DIRECTS`` (a person) and ``DIRECTOR_OF`` (a
  board_seats         company): role, valid_from, valid_to, current
  group               GLEIF's ``SUBSIDIARY_OF``: consolidation_type
  declared_changes    the threshold notices behind the declared stakes
                      (France's AMF today), from the stats store
"""
from __future__ import annotations

from typing import Any

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Request

from src.api.agent_tools import agent_tool
from src.api.routers.countries import _cached
from src.api.routers.country_ownership import sources as register_sources
from src.data.graph.company_ownership import company_ownership
from src.data.graph.neo4j_client import Neo4jClient
from src.data.ownership_declared import SOURCES as DECLARED_SOURCES, declared_changes

router = APIRouter(prefix="/companies", tags=["companies"])

_GLEIF = {"name": "GLEIF Level 2: who owns whom",
          "url": ("https://www.gleif.org/en/lei-data/access-and-use-lei-data/"
                  "level-2-data-who-owns-whom")}


def _datasets(profile: dict[str, Any]) -> list[str]:
    seen: list[str] = []
    for key in ("owners", "holdings", "directors", "board_seats"):
        for row in profile[key]["items"]:
            ds = (row.get("stake") or row.get("seat") or {}).get("source_dataset")
            if ds and ds not in seen:
                seen.append(ds)
    return seen


def ownership_sources(profile: dict[str, Any], declared: list[dict]) -> list[dict]:
    """Where this page's links come from, each once: the registers, the
    declared-change sources, then GLEIF if the group is shown."""
    declared_ds = {d.dataset: d for d in DECLARED_SOURCES}
    out: list[dict] = []
    registers = [ds for ds in _datasets(profile) if ds not in declared_ds]
    if registers:
        out.extend(r for r in register_sources(registers) if r.get("url") != _GLEIF["url"]
                   and "gleif" not in (r.get("name") or "").lower())
    for ds in dict.fromkeys([*_datasets(profile), *(d["dataset"] for d in declared)]):
        if ds in declared_ds:
            out.append({"name": declared_ds[ds].name, "url": declared_ds[ds].url})
    group = profile["group"]
    if group["parents"] or group["subsidiaries"]["total"]:
        out.append(_GLEIF)
    return out


@router.get(
    "/{gmr_id}/ownership",
    responses={404: {"description": "No such company"}},
    openapi_extra=agent_tool(
        name="company_ownership",
        when=("the user asks who owns or controls a company, who sits on its board, what "
              "stakes it holds in other companies, its corporate group, or how a holder's "
              "declared stake in it changed over time"),
        group="companies"),
)
@inject
def company_ownership_endpoint(gmr_id: str, request: Request, *,
                               neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """A company's owners (companies and people, with stakes, dates and
    source), its holdings, the people and companies on its board (current
    and former), the boards it sits on, its GLEIF parents and subsidiaries,
    and the threshold notices declared about it. Its SAME_AS twins are read
    as one company."""

    def compute():
        with neo4j.session() as session:
            profile = company_ownership(session, gmr_id)
        if profile is None:
            return None
        keys = profile.pop("_history_keys")
        stats = getattr(request.app.state, "fontem_stats_source", None)
        declared = declared_changes(stats, keys["isins"], keys["notices"])
        return {**profile, "declared_changes": declared,
                "sources": ownership_sources(profile, declared)}

    out = _cached(("company-ownership", gmr_id), compute)
    if out is None:
        raise HTTPException(status_code=404, detail="no such company")
    return out
