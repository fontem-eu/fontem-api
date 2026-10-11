"""GET /wikidata/{qid}: what Wikidata says about an item, from our mirror.

Profiles call this with the ``wikidata_qid`` the company, authority and
lobbyist responses carry, and so does the assistant. Labels come back in
``lang`` where Wikidata has them, English otherwise.
"""
from __future__ import annotations

from typing import Annotated, Any

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query

from src.api.lang import safe_lang
from src.data.sparql.wikidata_mirror import QID, MirrorUnavailable, WikidataMirror

router = APIRouter(tags=["wikidata"])


@router.get(
    "/wikidata/{qid}",
    responses={
        404: {"description": "No such item in the mirror."},
        503: {"description": "The Wikidata mirror did not answer."},
    },
)
@inject
def wikidata_item(
    qid: str,
    lang: Annotated[str | None, Query(max_length=10)] = None,
    *,
    mirror: FromDishka[WikidataMirror | None],
) -> dict[str, Any]:
    """Label, description and facts of one Wikidata item."""
    if not QID.match(qid):
        raise HTTPException(status_code=404, detail="not a Wikidata item id")
    if mirror is None:
        raise HTTPException(status_code=503, detail="Wikidata mirror not configured")
    try:
        item = mirror.item(qid, safe_lang(lang) or "en")
    except MirrorUnavailable as exc:
        raise HTTPException(status_code=503, detail="Wikidata mirror unavailable") from exc
    if item is None:
        raise HTTPException(status_code=404, detail="no such item in the mirror")
    return item
