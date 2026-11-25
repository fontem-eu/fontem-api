"""
Persons API Router
===================
The people national company registers name -- owners and board members
(Zucman Z2, the owner's decision of 2026-11-25), keyed by gmr_id.
"""
from __future__ import annotations

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query

from src.analysis.person_data_source import PersonDataSource


router = APIRouter(prefix="/persons", tags=["persons"])


@router.get("/search")
@inject
def search_persons(
    q: str = Query(..., min_length=1),
    limit: int = Query(10, ge=1, le=50),
    *,
    source: FromDishka[PersonDataSource],
):
    """Search persons by name."""
    return {"results": source.search_persons(q, limit=limit)}


@router.get("/{gmr_id}", responses={404: {"description": "No such person"}})
@inject
def person_detail(
    gmr_id: str,
    source: FromDishka[PersonDataSource],
):
    """A person, with the companies they sit on the board of or own shares in."""
    person = source.get_person(gmr_id)
    if person is None:
        raise HTTPException(status_code=404, detail="no such person")
    return {"person": person, "roles": source.get_person_roles(gmr_id)}
