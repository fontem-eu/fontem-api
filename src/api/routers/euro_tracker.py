"""Public Spending landing endpoints — country detection +
country-scoped "of interest" lists.

Two endpoints, both anonymous-callable:

  GET /euro-tracker/me/country
    → { "country": "PRT" | null, "source": "geoip"|"unknown" }

  GET /euro-tracker/recommendations?country=PRT&limit=10
    → { "country": "PRT",
        "companies":   [...top 10 companies HQ'd in PRT...],
        "authorities": [...top 10 authorities in PRT...] }
"""
from __future__ import annotations

import os
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Query, Request

from src.api.lang import safe_lang
from src.api.ttl_cache import KeyedStore
from src.data.graph.graph_recommendations_source import (
    GraphRecommendationsSource,
)
from src.services.ip_to_country import (
    IpToCountryService,
    client_ip_from_request,
)


router = APIRouter(prefix="/euro-tracker", tags=["euro-tracker"])

#: How long a country's rankings are reused, in seconds; 0 turns it off (the
#: tests do). Each is a ranking over every contract in the country: 4-72 s on
#: the production graph, and under the 2026-10-14 load test the Spending page
#: was the second thing to fail. The rankings move when the daily ETL lands,
#: so half a day costs nothing. Keyed without the reader's language: names
#: are translated per request, so 24 languages share one ranking.
RECOMMENDATIONS_TTL_ENV = "RECOMMENDATIONS_CACHE_SECONDS"
_recommendations = KeyedStore(maxsize=256)


def _recommendations_ttl() -> float:
    try:
        return float(os.environ.get(RECOMMENDATIONS_TTL_ENV, 43200))
    except ValueError:
        return 43200.0


def _remembered(key, compute):
    """``compute()``, kept for the TTL; one computation per key at a time, so
    a crowd opening Spending for one country waits for one ranking."""
    ttl = _recommendations_ttl()
    if ttl <= 0:
        return compute()
    return _recommendations.get_or_compute(key, ttl, compute)


@router.get("/me/country")
@inject
def me_country(
    request: Request,
    *,
    svc: FromDishka[IpToCountryService],
) -> dict:
    """Best-effort IP → alpha-3 country code.

    `source: "geoip"` when the lookup succeeded, `source: "unknown"`
    when the GeoIP DB isn't available or the IP didn't resolve. The
    frontend treats `country: null` as "show a country picker".
    """
    headers = dict(request.headers.items())
    remote_addr = request.client.host if request.client else None
    ip = client_ip_from_request(headers, remote_addr)
    country = svc.lookup(ip) if svc.available else None
    return {
        "country": country,
        "source": "geoip" if country else "unknown",
        # Surface the reason in unavailable cases so the front-end
        # can log / dev-mode-display it. Doesn't leak the user's IP.
        "geoip_unavailable_reason": (
            None if svc.available else svc.unavailable_reason
        ),
    }


@router.get("/recommendations")
@inject
def recommendations(
    country: str = Query(
        ..., min_length=3, max_length=3,
        description="Alpha-3 country code (PRT, DEU, FRA, …).",
    ),
    limit: int = Query(10, ge=1, le=50),
    lang: Annotated[str | None, Query(max_length=10,
                                      description="Reader's language, for authority names")] = None,
    *,
    svc: FromDishka[GraphRecommendationsSource],
) -> dict:
    """Top-N companies HQ'd in `country` + top-N authorities in
    `country`, both ranked by total contract value EUR.

    The two rankings aggregate every contract in the country (seconds to
    over a minute on prod, not the sub-second this once said), so they are
    kept for half a day; authority names are localised per request.
    """
    country_a3 = country.upper()
    companies = _remembered(("companies", country_a3, limit),
                            lambda: svc.top_companies_in_country(country_a3, limit=limit))
    ranking = _remembered(("authorities", country_a3, limit),
                          lambda: svc.top_authorities_in_country(country_a3, limit=limit))
    return {
        "country": country_a3,
        "companies": companies,
        "authorities": svc.localise_authorities(ranking, safe_lang(lang)),
    }
