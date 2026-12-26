"""
Company Lobbying API Router
===========================
A company's entries in the EU Transparency Register: each registration filed
by any of its SAME_AS records, as the register states it (category, declared
spend, people, interests, goals in the reader's language) with the EU legal
acts and Parliament procedures it says it follows. The full entry is the
lobbyist page's (/lobbyists/{disclosure_id}); src/data/graph/company_lobbying.py
says how the registrations are read.
"""
from __future__ import annotations

from typing import Annotated, Any

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query

from src.api.agent_tools import agent_tool
from src.api.lang import safe_lang
from src.api.routers.countries import _cached
from src.api.routers.country_ownership import _descriptions
from src.api.routers.lobbyists import registrant_profile
from src.data.graph.company_lobbying import company_lobbying
from src.data.graph.neo4j_client import Neo4jClient

router = APIRouter(prefix="/companies", tags=["companies"])

#: The loader whose description credits the register.
PRODUCER = "load_eu_lobbying"

#: What a registration on the company page says of the registrant: the
#: lobbyist page's profile (lobbyists.registrant_profile), less the finances,
#: memberships and activities it lists in full.
SUMMARY = (
    "disclosure_id", "name", "acronym", "category", "entity_form", "interest_represented",
    "country", "country_code", "city", "registered_on", "last_updated", "active",
    "declared_spend", "members_fte", "persons_involved", "ep_passes", "interests",
    "levels_of_interest", "goals", "goals_original", "goals_lang", "goals_translated",
    "goals_summary", "goals_summary_lang", "website", "register_url",
)


def registration(entry: dict[str, Any], lang: str | None) -> dict[str, Any]:
    """One register entry as the company page shows it."""
    profile = registrant_profile(entry["lobbyist"], [], lang)
    return {
        **{key: profile[key] for key in SUMMARY},
        "page": f"/lobbyist/{profile['disclosure_id']}",
        "filed_by": entry["filed_by"],
        "follows": {"legal_acts": entry["legal_acts"], "procedures": entry["procedures"]},
    }


def lobbying_sources(registrations: list[dict]) -> list[dict]:
    """The register, if the company has an entry in it."""
    if not registrations:
        return []
    return list(getattr(_descriptions().get(PRODUCER), "references", ()))


@router.get(
    "/{gmr_id}/lobbying",
    responses={404: {"description": "No such company"}},
    openapi_extra=agent_tool(
        name="company_lobbying",
        when=("the user asks whether a company lobbies the EU institutions, what it declares "
              "spending on lobbying, how many lobbyists or European Parliament passes it has, "
              "its interests and goals in the EU Transparency Register, or which EU laws and "
              "legislative procedures it follows"),
        group="companies"),
)
@inject
def company_lobbying_endpoint(gmr_id: str, lang: Annotated[str | None, Query()] = None, *,
                              neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """The company's EU Transparency Register entries, filed by any of its SAME_AS
    records: who registered, in which category, the declared lobbying spend band,
    people and Parliament passes, interests, goals and their summary (in ``lang``
    where translated), and the legal acts and procedures each follows. An empty
    list when the company has no entry."""
    language = safe_lang(lang)

    def compute():
        with neo4j.session() as session:
            found = company_lobbying(session, gmr_id, language)
        if found is None:
            return None
        registrations = [registration(e, language) for e in found["entries"]]
        return {"gmr_id": gmr_id, "name": found["name"], "registrations": registrations,
                "sources": lobbying_sources(registrations)}

    out = _cached(("company-lobbying", gmr_id, language), compute)
    if out is None:
        raise HTTPException(status_code=404, detail="no such company")
    return out
