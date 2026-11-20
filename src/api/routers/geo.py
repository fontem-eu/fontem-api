"""
Geo API Router
===============
Endpoints for geographic aggregation over the NUTS hierarchy.

- ``GET /geo/aggregate`` — aggregate entities/contracts by NUTS region.
- ``GET /geo/entity/{entity_id}/aggregate`` — entity-scoped contract map.
- ``GET /geo/nuts-boundaries`` — return bundled GeoJSON for a NUTS level.

Boundary geometry is bundled in the image (``src/api/data/nutsN.geojson``)
for all four NUTS levels (0–3).
"""
from __future__ import annotations

import functools
import gzip
import json
import os
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query, Request, Response

from src.analysis.geo_source import GeoSource
from src.data import eu_gate as eu_gate_policy
from src.data import geo_ip, nuts_gazetteer, nuts_locate
from src.nuts_api import index as nuts_index
from src.services.location_service import LocationService


from src.api.agent_tools import agent_tool

router = APIRouter(prefix="/geo", tags=["geo"])

_EU_GATE_DENY_HTML = """<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dargle is open to visitors in Europe</title>
<style>
:root{--paper:#faf3e6;--ink:#3e2b1f;--muted:#6b5442;--lapis:#1d4e9e;--umber:#7a4a28}
@media (prefers-color-scheme:dark){:root{--paper:#1f1827;--ink:#efe7da;--muted:#b9ac9c;
--lapis:#8fb0ea;--umber:#d0a27c}}
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;display:grid;place-items:center;
min-height:100vh;margin:0;padding:1.5rem;box-sizing:border-box;background:var(--paper);color:var(--ink)}
main{max-width:34rem}
.w{font-size:1.75rem;font-weight:800;letter-spacing:-.015em;margin:0 0 1.25rem;color:var(--lapis)}
.w span{color:var(--umber)}
h1{font-size:1.25rem;margin:0 0 .75rem}p{line-height:1.6;margin:0 0 .85rem}
.n{color:var(--muted);font-size:.85rem;margin-top:1.5rem}
</style></head><body><main>
<p class="w" aria-label="Dargle">D<span>ARG</span>LE</p>
<h1>Dargle is open to visitors in Europe</h1>
<p>It serves the EU, the EEA and EFTA countries, the EU enlargement countries and the
UK. Your connection appears to come from somewhere else.</p>
<p>If you are in one of those places, a VPN or a company network may be routing your
traffic through another country. Turning the VPN off usually solves it.</p>
<p class="n">Dargle is an independent citizen initiative, not affiliated with the
European Union.</p>
</main></body></html>"""


@router.get("/eu-gate", include_in_schema=False)
def eu_gate(request: Request) -> Response:
    """Traefik forwardAuth target gating the public dargle.eu ingress.

    204 admits the request; the 403 body is served to the visitor
    verbatim by Traefik. Decision logic (and its fail-open stance)
    lives in src.data.eu_gate.
    """
    ip = geo_ip.client_ip_from(
        request.headers.get("x-forwarded-for"),
        request.headers.get("x-real-ip"),
        request.client.host if request.client else None,
    )
    user_agent = request.headers.get("user-agent")
    if eu_gate_policy.is_allowed(ip, user_agent):
        return Response(status_code=204)
    if eu_gate_policy.is_link_preview(
            request.headers.get("x-forwarded-method"),
            request.headers.get("x-forwarded-uri"),
            user_agent):
        # Traefik copies this onto the request (authResponseHeaders), and
        # fontem-web answers it with the page's card and nothing else.
        return Response(status_code=204, headers={"X-Dargle-Preview": "1"})
    return Response(content=_EU_GATE_DENY_HTML, status_code=403,
                    media_type="text/html")


@router.get("/client-language")
def client_language(request: Request, response: Response) -> dict:
    """Coarse first-visit language hint from the caller's IP country.

    The SPA calls this only when the visitor has no stored language
    preference. Country-level only, resolved against a local database —
    the IP is not logged or stored, and the response is uncacheable so
    proxies can't leak one visitor's hint to another.
    """
    response.headers["Cache-Control"] = "no-store, private"
    ip = geo_ip.client_ip_from(
        request.headers.get("x-forwarded-for"),
        request.headers.get("x-real-ip"),
        request.client.host if request.client else None,
    )
    country = geo_ip.country_for(ip) if ip else None
    return {
        "country": country,
        "lang": geo_ip.language_for_country(country),
    }


@router.get("/client-region")
def client_region(request: Request, response: Response,
                  lang: Annotated[str | None, Query(max_length=8)] = None) -> dict:
    """The caller's country and NUTS 3 region, estimated from their IP.

    Seeds the profile "where you're from" default, and ranks search results
    near the reader (the page sends the region with its search, see
    /search/results ``near``). Country from DB-IP's country database; region
    from DB-IP's city database (an approximate position) and the NUTS 2024
    boundaries, ``null`` where either is unknown. Resolved against local files:
    the IP is neither logged nor stored, and the response is uncacheable so
    proxies can't leak one visitor's estimate to another. Returns alpha-3,
    the NUTS-0 (alpha-2) code the region picker uses (GRC -> EL), and the
    region's code and name in ``lang``.
    """
    response.headers["Cache-Control"] = "no-store, private"
    ip = geo_ip.client_ip_from(
        request.headers.get("x-forwarded-for"),
        request.headers.get("x-real-ip"),
        request.client.host if request.client else None,
    )
    # The MaxMind/db-ip database keys countries by ISO alpha-2
    # (`country.iso_code`), so normalise before converting: feeding an
    # alpha-2 straight to alpha3_to_alpha2() matches nothing and returns
    # a null nuts0 for every visitor.
    a2 = geo_ip.country_for(ip) if ip else None
    a3 = LocationService.to_alpha3(a2) if a2 else None
    nuts0 = LocationService.alpha3_to_alpha2(a3) if a3 else None
    region = _region_of(ip, nuts0)
    return {"country_alpha3": a3, "nuts0": nuts0,
            "nuts3": region.code if region else None,
            "nuts3_name": _region_name(region, lang) if region else None}


def _region_name(region: nuts_locate.Region, lang: str | None) -> str:
    """The region's name in ``lang``, or its own name in its own language
    where the gazetteer's translations were borrowed from the code it
    replaced: PT1A0 and PT1B0 both carry PT170's "Lisbon metropolitan area",
    which is neither of them since the 2024 split."""
    entry = (nuts_gazetteer.document().get("regions") or {}).get(region.code) or {}
    borrowed = any(src.startswith("wikidata:") and src != f"wikidata:{region.code}"
                   for src in entry.get("src") or [])
    if borrowed:
        return entry.get("native") or region.name
    named = nuts_gazetteer.localised(nuts_gazetteer.resolve_language(lang)).get(region.code)
    return (named or {}).get("name") or region.name


def _region_of(ip: str | None, nuts0: str | None) -> nuts_locate.Region | None:
    """The NUTS 3 region of ``ip``'s approximate position, when it lies in
    the country the country database gives (two databases that disagree
    about the country say nothing useful about the region)."""
    location = geo_ip.location_for(ip) if ip else None
    if location is None:
        return None
    region = nuts_locate.region_at(location[0], location[1])
    if region is None or (nuts0 and region.code[:2] != nuts0):
        return None
    return region


_BOUNDARIES_DIR = os.path.join(os.path.dirname(__file__), "..", "data")


def _localise_labels(rows: list[dict], lang: str | None, key: str = "label") -> list[dict]:
    """Rewrite region labels in the caller's language, in place.

    The aggregate queries read `region.name` from the graph, which holds
    Eurostat's Latin transliteration — so a choropleth said "Attiki" and
    "Voreia Elláda" to a Greek reader and "Kentriki Elláda" to an English
    one, while the region picker two clicks away said "Attica Region". Same
    gazetteer, same answer everywhere. A code the gazetteer does not carry
    (a retired vintage still in the data) keeps the label it came with.
    """
    named = nuts_gazetteer.localised(nuts_gazetteer.resolve_language(lang))
    for row in rows:
        entry = named.get(row.get("nuts_code") or "")
        if entry:
            row[key] = entry["name"]
    return rows


@router.get(
    "/aggregate",
    openapi_extra=agent_tool(
        name="regional_aggregate",
        when="the user asks how much activity sits in a region rather than in one entity",
        group="geography"),
)
@inject
def aggregate(  # pylint: disable=too-many-arguments
    level: int = Query(0, ge=0, le=3, description="NUTS level (0–3)"),
    metric: str = Query(
        "companies",
        description="Metric to aggregate: companies, contracts, or contracts_eur",
    ),
    scope_nuts: str | None = Query(
        None,
        description="Required when level=3 — a NUTS 1 ancestor to cap query size",
    ),
    connected_to_country: str | None = Query(
        None,
        description=(
            "Alpha-3 country code. Restrict to entities with a graph path to "
            "any entity of that country (e.g. RUS for geopolitical queries)."
        ),
    ),
    lang: Annotated[str | None, Query(
        max_length=16,
        description="Language for the region labels (EU-24 code). Default English.",
    )] = None,
    *,
    source: FromDishka[GeoSource],
):
    """Aggregate a metric across NUTS regions at the requested level."""
    try:
        rows = source.aggregate_by_nuts(
            level=level,
            metric=metric,
            scope_nuts=scope_nuts,
            connected_to_country=connected_to_country,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "level": level,
        "metric": metric,
        "scope_nuts": scope_nuts,
        "connected_to_country": connected_to_country,
        "regions": _localise_labels(rows, lang),
    }


@router.get("/entity/{entity_id}/aggregate")
@inject
def entity_aggregate(  # pylint: disable=too-many-arguments
    entity_id: str,
    level: int = Query(0, ge=0, le=3, description="NUTS level (0–3)"),
    metric: str = Query(
        "contracts",
        description="Metric: contracts (count) or contracts_eur (EUR sum)",
    ),
    scope_nuts: str | None = Query(
        None,
        description=(
            "Ancestor NUTS code — restrict results to regions whose code "
            "starts with this prefix (e.g. 'DE' for all German regions)."
        ),
    ),
    lang: Annotated[str | None, Query(
        max_length=16,
        description="Language for the region labels (EU-24 code). Default English.",
    )] = None,
    *,
    source: FromDishka[GeoSource],
):
    """Aggregate one entity's contract volume by NUTS region.

    Works for both Company (gmr_id) and Authority (authority_id).
    """
    try:
        rows = source.aggregate_entity_by_nuts(
            entity_id=entity_id,
            level=level,
            metric=metric,
            scope_nuts=scope_nuts,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "entity_id": entity_id,
        "level": level,
        "metric": metric,
        "scope_nuts": scope_nuts,
        "regions": _localise_labels(rows, lang),
    }


@router.get("/nuts-regions", deprecated=True)
def nuts_regions(
    codes: Annotated[str | None, Query(max_length=2000)] = None,
    lang: Annotated[str | None, Query(max_length=16)] = None,
):
    """Deprecated — use ``GET /nuts/regions``.

    Kept so the web app keeps working across a deploy where the API rolls
    before it does; it delegates to the public surface rather than keeping a
    second implementation of the same lookup. Remove once nothing calls it.
    """
    wanted = None
    if codes is not None:
        wanted = {c.strip().upper() for c in codes.split(",") if c.strip()}
        if not wanted:
            return {"regions": [], "lang": nuts_gazetteer.resolve_language(lang)}
    language = nuts_gazetteer.resolve_language(lang)
    out = [
        {"code": rec["code"], "name": rec["name"], "level": rec["level"],
         "name_latn": rec["name_latn"], "name_native": rec["name_native"],
         "name_source": rec["name_source"]}
        for rec in (nuts_index.localised(r, language, with_names=False)
                    for r in nuts_index.records().values())
        if wanted is None or rec["code"] in wanted
    ]
    out.sort(key=lambda r: (r["level"], nuts_gazetteer.fold(r["name"])))
    return {"regions": out, "lang": language}


@router.get("/nuts-search-index", deprecated=True)
def nuts_search_index():
    """Deprecated — use ``GET /nuts/search``, which ranks server-side.

    This shipped a folded index for the client to match against, which meant
    two implementations of the same ranking and a folding contract that had
    to agree character for character across two languages. Kept only until
    the deployed web app stops asking for it.
    """
    return {"terms": nuts_gazetteer.search_index()}


def _regions_from_boundaries(wanted: set[str] | None) -> list[dict]:
    """Code/level/name straight from the bundled boundary files."""
    out = []
    for level in range(4):
        path = os.path.abspath(
            os.path.join(_BOUNDARIES_DIR, f"nuts{level}.geojson")
        )
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        for feat in data.get("features", []):
            props = feat.get("properties") or {}
            code = props.get("nuts_code")
            if code and (wanted is None or code.upper() in wanted):
                name = (props.get("name") or code).strip()
                out.append({"code": code, "name": name, "level": level,
                            "name_latn": "", "name_native": name,
                            "name_source": "native"})
    out.sort(key=lambda r: (r["level"], r["name"]))
    return out


@router.get("/nuts-boundaries")
def nuts_boundaries(
    request: Request,
    level: int = Query(0, ge=0, le=3),
    lang: Annotated[str | None, Query(
        max_length=16,
        description="Language for feature names (EU-24 code). Default English.",
    )] = None,
):
    """Return bundled GeoJSON boundaries for a NUTS level.

    Feature names are localised from the gazetteer, with the Eurostat forms
    kept alongside as `name_native` and `name_latn`. The files themselves
    carry only the national-language name — and carry it with Eurostat's
    stray whitespace, so a map label read "Αττική " with a trailing space.

    The files only change with a deploy, so each (level, language) is built,
    serialised and gzipped once per process and browsers may keep it for a
    day. It used to be re-read, re-encoded and re-compressed on every call —
    up to 1.9 MB of coordinates, three or four times per Atlas page view.
    """
    path = os.path.abspath(os.path.join(_BOUNDARIES_DIR, f"nuts{level}.geojson"))
    if not os.path.isfile(path):
        raise HTTPException(
            status_code=501,
            detail=f"Boundaries for NUTS {level} are not bundled yet.",
        )
    packed = _boundaries_gzipped(path, nuts_gazetteer.resolve_language(lang))
    headers = {"Cache-Control": "public, max-age=86400", "Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", ""):
        headers["Content-Encoding"] = "gzip"
        return Response(packed, media_type="application/json", headers=headers)
    return Response(gzip.decompress(packed), media_type="application/json", headers=headers)


@functools.lru_cache(maxsize=128)
def _boundaries_gzipped(path: str, language: str) -> bytes:
    """One level's boundaries in one language, as gzipped JSON.

    Only the compressed form is kept (a level-3 file is 1.9 MB of JSON and
    about 0.5 MB gzipped); the rare client that cannot take gzip gets it
    decompressed on the way out."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    # Enrich each feature with the country's alpha-3 code (derived from the NUTS
    # 2-letter prefix). Alpha-3 is the platform's canonical country key, so this
    # lets alpha-3 datasets join to boundaries — not only NUTS codes.
    named = nuts_gazetteer.localised(language)
    for feat in data.get("features", []):
        props = feat.get("properties") or {}
        code = props.get("nuts_code") or ""
        a3 = LocationService.alpha2_to_alpha3(code[:2]) if len(code) >= 2 else None
        if a3:
            props["country_a3"] = a3
        entry = named.get(code)
        if entry:
            props["name"] = entry["name"]
            props["name_native"] = entry["name_native"]
            props["name_latn"] = entry["name_latn"]
        elif props.get("name"):
            props["name"] = props["name"].strip()
    plain = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return gzip.compress(plain, compresslevel=6)
