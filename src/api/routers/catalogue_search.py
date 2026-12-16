"""GET /catalogue/search — which of Dargle's data answers a question, and how to ask it.

For the assistant above all: instead of reading the whole catalogue and graph
schema on every turn, it asks for what a question is about and gets the few data
sets, sources and articles that answer it, with the breakdowns that matched and
a query to start from. Words are widened with EuroVoc ("violence" finds the
offences table by its "Rape" and "Serious assault") and matched by meaning too
(src/catalogue_search).
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request

from src.api.agent_tools import agent_tool
from src.catalogue_search.service import CatalogueSearch, from_env

router = APIRouter(prefix="/catalogue", tags=["catalogue"])


def _search(request: Request) -> CatalogueSearch:
    state = request.app.state
    found = getattr(state, "catalogue_search", None)
    if found is None:
        found = from_env(getattr(state, "fontem_stats_source", None))
        state.catalogue_search = found
    return found


@router.get(
    "/search",
    openapi_extra=agent_tool(
        name="find_data",
        when=("you need to know which of Dargle's data can answer something, and how to "
              "query it: describe the subject in plain words, e.g. 'violence against women', "
              "'house prices', 'how members voted on the AI Act', 'company profits'. "
              "A result's fit is how much of the subject it holds (1: all of it) and "
              "missing names the words it lacks; when every result lacks the subject, "
              "Dargle does not hold that data"),
        group="discovery", core=True),
)
def search_catalogue(
    request: Request,
    q: Annotated[str, Query(min_length=2, max_length=300,
                            description="The subject, in plain words, any EU language")],
    limit: Annotated[int, Query(ge=1, le=20, description="How many results")] = 5,
) -> dict:
    """The data sets, sources and articles that answer a subject, best first: each
    with what matched, how much of the subject it holds (fit, and the words it
    lacks as missing), the breakdowns that fit and how to query it."""
    return _search(request).search(q, limit)
