"""
Entity Pages API Router
=======================
What the one-page profiles read beyond the endpoints that came first
(src/data/graph/entity_pages.py says what each read follows):

  /companies/{gmr_id}/filings   regulated information filed with the AMF
  /companies/{gmr_id}/market    listings and their venues, venues operated,
                                sanctions entries matched to the company
  /funds/{gmr_id}               an investment fund (GLEIF's record)
  /venues/{mic}                 a trading venue (ISO 10383)
  /venues/{mic}/issuers         who trades on it
  /legal-acts/{celex}           a legal act and what the graph ties to it
  /sanctions/{entity_id}        an entry of the EU sanctions list

The company reads take a fund's gmr_id as well: a fund's page shows its
listings and filings the same way.
"""
from __future__ import annotations

import re
from typing import Annotated, Any, Callable

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query
from neo4j import READ_ACCESS

from src.api.agent_tools import agent_tool
from src.api.lang import safe_lang
from src.api.routers.countries import _cached
from src.data.graph import entity_pages as pages
from src.data.graph.neo4j_client import Neo4jClient
from src.data.graph.wikidata_link import linked_qid

router = APIRouter(tags=["entity-pages"])

#: A MIC is four letters or digits (ISO 10383).
_MIC = re.compile(r"^[A-Z0-9]{4}$")
#: A CELEX number: a sector digit or letter, then letters, digits and the
#: few marks EUR-Lex uses in corrigenda and consolidated versions.
_CELEX = re.compile(r"^[0-9CE][0-9A-Z()_.\-]{4,30}$")

_NO_COMPANY = {404: {"description": "no such company or fund"}}


def _read(neo4j: Neo4jClient, read: Callable[[Any], Any]) -> Any:
    with neo4j.session(default_access_mode=READ_ACCESS) as session:
        return read(session)


def _found(value: Any, what: str) -> Any:
    if value is None:
        raise HTTPException(status_code=404, detail=f"no such {what}")
    return value


@router.get(
    "/companies/{gmr_id}/filings",
    responses=_NO_COMPANY,
    openapi_extra=agent_tool(
        name="company_filings",
        when=("the user asks what a French-listed company disclosed to the market: annual "
              "or half-year reports, inside information, voting rights, buybacks, "
              "after you have its id"),
        params=("kind", "limit", "offset"),
        group="companies"),
)
@inject
def company_filings_endpoint(  # pylint: disable=too-many-arguments
    gmr_id: str,
    kind: Annotated[str | None, Query(max_length=200,
                                      description="Only filings of this kind (its English "
                                                  "name, as `kinds` lists them)")] = None,
    lang: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    *,
    neo4j: FromDishka[Neo4jClient],
) -> dict[str, Any]:
    """The regulated information the company filed with France's AMF (DILA's
    info-financière), newest first, with a link to each document and how
    many filings of each kind there are. Its SAME_AS twins count as itself."""
    code = safe_lang(lang)
    out = _cached(("company-filings", gmr_id, kind, code, limit, offset),
                  lambda: _read(neo4j, lambda s: pages.company_filings(
                      s, gmr_id, kind=kind, lang=code, limit=limit, offset=offset)))
    return _found(out, "company")


@router.get(
    "/companies/{gmr_id}/market",
    responses=_NO_COMPANY,
    openapi_extra=agent_tool(
        name="company_market",
        when=("the user asks where a company's shares or bonds trade, which exchanges or "
              "trading venues it operates, or whether it is on the EU sanctions list"),
        group="companies"),
)
@inject
def company_market_endpoint(gmr_id: str, *, neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """The company's listings (ISIN, ticker, currency) with the venue each
    trades on and that venue's operator, the trading venues the company
    operates, and the EU sanctions list entries matched to it."""
    out = _cached(("company-market", gmr_id),
                  lambda: _read(neo4j, lambda s: pages.company_market(s, gmr_id)))
    return _found(out, "company")


@router.get(
    "/funds/{gmr_id}",
    responses={404: {"description": "no such fund"}},
    openapi_extra=agent_tool(
        name="fund_profile",
        when="the user asks about an investment fund, after you have its id",
        group="companies"),
)
@inject
def fund_endpoint(gmr_id: str, *, neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """An investment fund as GLEIF registers it: legal form, jurisdiction,
    address, status, the NUTS regions it is in, how many listings, sub-funds
    and directors it has, and its Wikidata item. Its managers, umbrella,
    owners and holdings are at /companies/{gmr_id}/ownership."""

    def compute():
        with neo4j.session(default_access_mode=READ_ACCESS) as session:
            fund = pages.fund_profile(session, gmr_id)
            if fund is not None:
                fund["wikidata_qid"] = linked_qid(session, "InvestmentFund", gmr_id)
            return fund

    return _found(_cached(("fund", gmr_id), compute), "fund")


def _mic(mic: str) -> str:
    code = mic.strip().upper()
    if not _MIC.match(code):
        raise HTTPException(status_code=404, detail="no such venue")
    return code


@router.get(
    "/venues/{mic}",
    responses={404: {"description": "no such venue"}},
    openapi_extra=agent_tool(
        name="trading_venue",
        when=("the user asks about a stock exchange or trading venue (by name or MIC): "
              "who operates it, its segments, how much trades there"),
        group="companies"),
)
@inject
def venue_endpoint(mic: str, *, neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """A trading venue by its MIC: name, kind of market, status, country,
    who operates it, the market it is a segment of or its own segments, and
    how many listings trade on it."""
    code = _mic(mic)
    out = _cached(("venue", code), lambda: _read(neo4j, lambda s: pages.venue_profile(s, code)))
    return _found(out, "venue")


@router.get("/venues/{mic}/issuers", responses={404: {"description": "no such venue"}})
@inject
def venue_issuers_endpoint(
    mic: str,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    *,
    neo4j: FromDishka[Neo4jClient],
) -> dict[str, Any]:
    """The companies and funds whose securities trade on the venue, those
    with the most listings there first."""
    code = _mic(mic)
    return _cached(("venue-issuers", code, limit, offset),
                   lambda: _read(neo4j, lambda s: pages.venue_issuers(
                       s, code, limit=limit, offset=offset)))


@router.get(
    "/legal-acts/{celex}",
    responses={404: {"description": "no such act"}},
    openapi_extra=agent_tool(
        name="legal_act",
        when=("the user asks about an EU regulation, directive or decision (by CELEX "
              "number): what it amends, how Parliament voted, who lobbies on it, who is "
              "sanctioned under it"),
        group="general"),
)
@inject
def legal_act_endpoint(celex: str, lang: Annotated[str | None, Query()] = None, *,
                       neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """An EU legal act by its CELEX number, with the acts it amends, is
    based on, corrects or extends and those that do so to it, the procedure
    that produced it and Parliament's votes on it, the lobbyists who follow
    it, the sanctions designated under it, the sanctions regimes it
    established and the citizens' initiatives it registered or answered."""
    code = celex.strip().upper()
    if not _CELEX.match(code):
        raise HTTPException(status_code=404, detail="no such act")
    lang_code = safe_lang(lang)
    out = _cached(("legal-act", code, lang_code),
                  lambda: _read(neo4j, lambda s: pages.legal_act(s, code, lang_code)))
    return _found(out, "act")


@router.get(
    "/sanctions/{entity_id}",
    responses={404: {"description": "no such entry"}},
    openapi_extra=agent_tool(
        name="sanction_entry",
        when="the user asks about a person or entity on the EU sanctions list",
        group="general"),
)
@inject
def sanction_endpoint(entity_id: str, lang: Annotated[str | None, Query()] = None, *,
                      neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """One entry of the EU sanctions list: names, regime, designation date,
    reasons, the acts that designated it, the regimes those acts belong to,
    the countries it concerns and the companies matched to it."""
    lang_code = safe_lang(lang)
    out = _cached(("sanction", entity_id, lang_code),
                  lambda: _read(neo4j, lambda s: pages.sanction_entry(s, entity_id, lang_code)))
    return _found(out, "entry")
