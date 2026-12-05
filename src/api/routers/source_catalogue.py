"""GET /catalogue/sources — the platform's source catalogue, for the
Catalogue page (the owner's decision of 2026-12-05).

Read from the graph, where load_source_catalogue puts it: the worldwide and
EU-wide sources on their own, and each kind of national source with its
instance in each country. Every EU member state is listed so the page can
show the countries where nothing has been found yet, which is different from
a country known to have nothing.

The backlog reference (``issue``) stays internal: it names the private
tracker.
"""
from __future__ import annotations

import time
from collections import Counter
from typing import Any

import pycountry
from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter

from src.api.routers.countries import MEMBER_STATES
from src.data.graph.neo4j_client import Neo4jClient

router = APIRouter(prefix="/catalogue", tags=["catalogue"])

#: The catalogue changes once a day; ten minutes keeps a fresh load visible
#: the same morning without a query per page view.
CACHE_SECONDS = 600
_cache: dict[str, tuple[float, dict[str, Any]]] = {}

#: Fields not served: the private tracker reference.
_INTERNAL = ("issue",)

_SOURCES = """
MATCH (s:DataSource)
OPTIONAL MATCH (s)-[:IN_CATEGORY]->(c:SourceCategory)
OPTIONAL MATCH (s)-[:COVERS]->(k:Country)
RETURN s{.*} AS source, c.category_id AS category, k.label AS country_name
"""

_CATEGORIES = "MATCH (c:SourceCategory) RETURN c{.*} AS category"


def _public(source: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in source.items() if k not in _INTERNAL and not k.startswith("_")}


def _country_name(code: str) -> str:
    found = pycountry.countries.get(alpha_3=code)
    return getattr(found, "common_name", None) or (found.name if found else code)


def assemble(source_rows: list[dict], category_rows: list[dict]) -> dict[str, Any]:
    """The page's shape: global sources, categories with their instances,
    the member states, and counts by status."""
    instances: dict[str, list[dict[str, Any]]] = {}
    sources = []
    for row in source_rows:
        src = _public(row["source"])
        if src.get("scope") == "national" and row.get("category"):
            src["country_name"] = row.get("country_name") or _country_name(src["country"])
            instances.setdefault(row["category"], []).append(src)
        else:
            sources.append(src)
    categories = []
    for row in category_rows:
        cat = _public(row["category"])
        cat["instances"] = sorted(instances.get(cat["category_id"], []),
                                  key=lambda s: (s["country_name"], s["name"]))
        categories.append(cat)
    return {
        "sources": sorted(sources, key=lambda s: (s.get("theme") or "", s["name"])),
        "categories": sorted(categories, key=lambda c: c["name"]),
        "member_states": [{"code": c, "name": _country_name(c)} for c in sorted(MEMBER_STATES)],
        "counts": dict(Counter(row["source"]["status"] for row in source_rows)),
    }


@router.get("/sources")
@inject
def catalogue_sources(*, neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """The source catalogue: every dataset and data source the platform uses,
    plans to use or has assessed, with whether it has been taken in. Worldwide
    and EU-wide sources are listed on their own; national ones are grouped by
    kind (company register, beneficial-ownership register, procurement
    portal...), each with its instance per country."""
    hit = _cache.get("sources")
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    with neo4j.session() as session:
        source_rows = session.run(_SOURCES).data()
        category_rows = session.run(_CATEGORIES).data()
    out = assemble(source_rows, category_rows)
    _cache["sources"] = (time.time(), out)
    return out
