"""
Company Capital API Router
==========================
A listed company's capital as its regulated filings state it (France's
info-financière, read by src/infofin): its shares and voting rights by date,
the owners' tables of its annual reports, and its buybacks. Each row links to
the PDF it was read from; src/data/company_capital.py says what each list is.
"""
from __future__ import annotations

from typing import Any

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Request

from src.api.agent_tools import agent_tool
from src.api.routers.countries import _cached
from src.api.routers.country_ownership import _descriptions
from src.data.company_capital import company_capital
from src.data.graph.company_ownership import CLASS
from src.data.graph.neo4j_client import Neo4jClient

router = APIRouter(prefix="/companies", tags=["companies"])

#: The loader whose description credits the filings.
PRODUCER = "load_info_financiere"


def capital_sources(capital: dict[str, Any]) -> list[dict]:
    """The filings' source, if anything was read from them."""
    found = (capital["share_counts"] or capital["owners_tables"]
             or any(capital["buybacks"].values()))
    if not found:
        return []
    return list(getattr(_descriptions().get(PRODUCER), "references", ()))


@router.get(
    "/{gmr_id}/capital",
    responses={404: {"description": "No such company"}},
    openapi_extra=agent_tool(
        name="company_capital",
        when=("the user asks how many shares or voting rights a listed company has, who its "
              "annual reports list as its shareholders (including the public, treasury shares "
              "and employees), or about its share buybacks and liquidity contract"),
        group="companies"),
)
@inject
def company_capital_endpoint(gmr_id: str, request: Request, *,
                             neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """A listed company's shares and voting rights by date, the owners' tables
    of its annual reports (every row as printed), its buyback programmes, its
    liquidity contract (balances, and what it bought and sold by period) and its
    own trades by month. Read for the company and its SAME_AS twins together."""

    def compute():
        with neo4j.session() as session:
            cls = session.run(CLASS, gid=gmr_id).single()
        if cls is None or not cls["ids"]:
            return None
        stats = getattr(request.app.state, "fontem_stats_source", None)
        capital = company_capital(stats, list(cls["gids"]) or [gmr_id])
        return {"gmr_id": gmr_id, "name": cls["name"], **capital,
                "sources": capital_sources(capital)}

    out = _cached(("company-capital", gmr_id), compute)
    if out is None:
        raise HTTPException(status_code=404, detail="no such company")
    return out
