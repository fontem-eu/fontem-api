"""
Company Facts API Router
========================
What the registers and the notices say a company is: its identifiers (LEI,
VAT, register numbers, SEC CIK), legal form, status, founding and striking-off
dates, activity code, share capital, size, addresses, other names, and what its
tender notices give (towns, regions, websites, size, listing). Every distinct
value across its SAME_AS records; src/data/graph/company_facts.py says how.
"""
from __future__ import annotations

from typing import Annotated, Any

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query

from src.api.agent_tools import agent_tool
from src.api.lang import safe_lang
from src.api.routers.countries import _cached
from src.api.routers.country_ownership import _descriptions
from src.data.graph.company_facts import company_facts
from src.data.graph.neo4j_client import Neo4jClient

router = APIRouter(prefix="/companies", tags=["companies"])

#: A national register's facts, by the country of the record that gives them.
_NATIONAL_REGISTERS = {"FRA": "register_fr", "LVA": "register_lv"}


def _producers(found: dict[str, Any], countries: list[str]) -> list[str]:
    ids, legal, activity = found["identifiers"], found["legal"], found["activity"]
    out = []
    if ids["lei"] or ids["former_leis"] or legal["legal_forms"] or legal["lei_status"]:
        out.append("load_gleif")
    if activity["codes"] or activity["share_capital"] or activity["size"] or legal["struck_off"]:
        out.extend(_NATIONAL_REGISTERS[c] for c in countries if c in _NATIONAL_REGISTERS)
    if any(found["notices"].values()):
        out.append("load_ted_company_profiles")
    if ids["cik"]:
        out.append("load_us_companies")
    return list(dict.fromkeys(out))


def facts_sources(found: dict[str, Any]) -> list[dict]:
    """The sources the facts come from, as their loaders describe them."""
    countries = found["countries"] + [a["country"] for a in found["addresses"] if a["country"]]
    described = _descriptions()
    out: list[dict] = []
    for producer in _producers(found, list(dict.fromkeys(countries))):
        for ref in getattr(described.get(producer), "references", ()):
            if ref not in out:
                out.append(ref)
    return out


@router.get(
    "/{gmr_id}/facts",
    responses={404: {"description": "No such company"}},
    openapi_extra=agent_tool(
        name="company_facts",
        when=("the user asks for a company's LEI, VAT or register number, legal form, "
              "whether it is active, when it was founded or struck off, its activity code, "
              "share capital, size, addresses, other names, or what tender notices say of it"),
        group="companies"),
)
@inject
def company_facts_endpoint(gmr_id: str, lang: Annotated[str | None, Query()] = None, *,
                           neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """A company's identifiers, legal form, status, dates, activity, share capital,
    size, addresses, other names and notice profile: every distinct value across
    its SAME_AS records, GLEIF's codes named. A sole trader's street address is
    left out."""
    language = safe_lang(lang)

    def compute():
        with neo4j.session() as session:
            found = company_facts(session, gmr_id, language)
        if found is None:
            return None
        return {**found, "sources": facts_sources(found)}

    out = _cached(("company-facts", gmr_id, language), compute)
    if out is None:
        raise HTTPException(status_code=404, detail="no such company")
    return out
