"""The European Parliament's plenary: politicians, what they said and how they
voted, and debates. Public records, published by the Parliament.
"""
from __future__ import annotations

import unicodedata
from typing import Annotated, Any, Literal

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Path, Query

from src.api import parliament_texts as texts
from src.api.lang import safe_lang
from src.data.graph.graph_parliament_source import GraphParliamentSource

router = APIRouter(tags=["parliament"])

PersonId = Annotated[str, Path(pattern=r"^\d{1,10}$", description="The Parliament's person number")]
DebateId = Annotated[str, Path(pattern=r"^MTG-PL-[0-9A-Z-]{10,60}$",
                               description="The Parliament's id of the agenda item")]
Limit = Annotated[int, Query(ge=1, le=50)]
Offset = Annotated[int, Query(ge=0, le=5_000)]
Lang = Annotated[str | None, Query(max_length=10)]

_NO_PERSON = {404: {"description": "No such politician"}}
_NO_DEBATE = {404: {"description": "No such debate"}}


@router.get("/politicians/{person_id}", responses=_NO_PERSON)
@inject
def politician(person_id: PersonId, lang: Lang = None, *,
               source: FromDishka[GraphParliamentSource]) -> dict[str, Any]:
    """A politician: affiliation, country, and how much they said and voted.

    `final_votes` counts roll calls on whole texts, refreshed every three
    hours; a vote by show of hands leaves no names, so it is in neither."""
    found = source.politician(person_id)
    if found is None:
        raise HTTPException(status_code=404, detail="no such politician")
    person = found["person"]
    return {
        "politician": texts.politician_view(
            {**person, "role": person.get("role") or found.get("role_since")}, safe_lang(lang)),
        "counts": {
            "speeches": found["speeches"], "debates": found["debates"],
            "final_votes": {side: person.get(f"final_votes_{side}") or 0
                            for side in ("for", "against", "abstention")}},
    }


@router.get("/politicians/{person_id}/speeches")
@inject
def politician_speeches(person_id: PersonId, limit: Limit = 20, offset: Offset = 0,
                        lang: Lang = None, *,
                        source: FromDishka[GraphParliamentSource]) -> dict[str, Any]:
    """What they said in plenary, newest first, with the debate it was in."""
    lang = safe_lang(lang)
    rows = source.speeches_of(person_id, limit + 1, offset)
    return {"has_more": len(rows) > limit, "results": [
        {**texts.speech_view(row["speech"], lang),
         "debate": texts.debate_view(row["debate"], lang)} for row in rows[:limit]]}


@router.get("/politicians/{person_id}/debates")
@inject
def politician_debates(person_id: PersonId, limit: Limit = 20, offset: Offset = 0,
                       lang: Lang = None, *,
                       source: FromDishka[GraphParliamentSource]) -> dict[str, Any]:
    """The debates they spoke in, newest first, and how often they did."""
    lang = safe_lang(lang)
    rows = source.debates_of(person_id, limit + 1, offset)
    return {"has_more": len(rows) > limit, "results": [
        {**(texts.debate_view(row["debate"], lang) or {}),
         "contributions": row["contributions"], "speeches": row["speeches"]}
        for row in rows[:limit]]}


@router.get("/politicians/{person_id}/votes")
@inject
def politician_votes(  # pylint: disable=too-many-arguments
    person_id: PersonId, limit: Limit = 20, offset: Offset = 0, lang: Lang = None,
    final: Annotated[bool, Query(
        description="Only votes on a whole text, not on its amendments")] = True, *,
    source: FromDishka[GraphParliamentSource],
) -> dict[str, Any]:
    """How they voted in roll calls, newest first.

    `position` is the vote that counted; `meant` is set when they declared
    afterwards that they had meant another."""
    lang = safe_lang(lang)
    rows = source.votes_of(person_id, final, limit + 1, offset)
    return {"has_more": len(rows) > limit, "results": [
        {**texts.vote_view(row["vote"], lang), "position": row["position"], "meant": row["meant"],
         "procedures": texts.procedures_of(row["procedures"], lang),
         "laws": texts.laws_of(row["procedures"], lang)} for row in rows[:limit]]}


@router.get("/debates")
@inject
def debates(limit: Limit = 20, offset: Offset = 0, lang: Lang = None, *,
            source: FromDishka[GraphParliamentSource]) -> dict[str, Any]:
    """Plenary debates, newest first."""
    lang = safe_lang(lang)
    total, rows = source.debates(limit, offset)
    return {"total": total, "results": [
        {**(texts.debate_view(row["debate"], lang) or {}),
         "speeches": row["speeches"], "speakers": row["speakers"],
         "procedures": texts.procedures_of(row["procedures"], lang),
         "laws": texts.laws_of(row["procedures"], lang)} for row in rows]}


@router.get("/debates/{debate_id}", responses=_NO_DEBATE)
@inject
def debate(debate_id: DebateId, lang: Lang = None, *,
           source: FromDishka[GraphParliamentSource]) -> dict[str, Any]:
    """One debate: who spoke by political group, the procedures it belongs
    to, and the votes and laws that came of them."""
    lang = safe_lang(lang)
    found = source.debate(debate_id)
    if found is None:
        raise HTTPException(status_code=404, detail="no such debate")
    node = found["debate"]
    return {
        "debate": {**(texts.debate_view(node, lang) or {}),
                   "start_time": node.get("start_time"), "end_time": node.get("end_time"),
                   "speeches": found["speeches"], "speakers": found["speakers"],
                   "report_url": texts.report_url(node.get("report_id"), lang)},
        "groups": texts.groups_of(found["spoke"], node.get("sitting_date") or ""),
        "procedures": texts.procedures_of(found["procedures"], lang),
        "laws": texts.laws_of(found["procedures"], lang),
        "votes": [texts.vote_view(row["vote"], lang) for row in found["votes"]],
    }


@router.get("/debates/{debate_id}/speeches")
@inject
def debate_speeches(debate_id: DebateId, limit: Limit = 20, offset: Offset = 0,
                    lang: Lang = None, *,
                    source: FromDishka[GraphParliamentSource]) -> dict[str, Any]:
    """What was said, in order, without the chair's announcements. Each
    speaker has the group and party they belonged to on that day."""
    lang = safe_lang(lang)
    rows = source.speeches_in(debate_id, limit + 1, offset)
    return {"has_more": len(rows) > limit, "results": [
        {**texts.speech_view(row["speech"], lang),
         "speaker": texts.speaker_view(row["speaker"], row["speech"])}
        for row in rows[:limit]]}


# ── The Parliament as a whole: /parliament ─────────────────────────────


def _folded(text: str | None) -> str:
    """Lower case without accents: "Pérez" is found by "perez"."""
    plain = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in plain if not unicodedata.combining(ch)).casefold()


@router.get("/parliament/overview")
@inject
def parliament_overview(*, source: FromDishka[GraphParliamentSource]) -> dict[str, Any]:
    """The Parliament today: its term, its seats by political group (with each
    group's countries and largest national parties) and by country, and what
    its plenary has done this term: sittings, debates, speeches, roll calls."""
    members = source.members()
    term = texts.current_term(members)
    activity = source.activity(term["since"]) if term["since"] else {}
    return {"term": term, "seats": texts.seats(members), "activity": activity}


@router.get("/parliament/members")
@inject
def parliament_members(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    status: Literal["current", "former", "all"] = "current",
    group: Annotated[str | None, Query(max_length=20)] = None,
    country: Annotated[str | None, Query(pattern=r"^[A-Z]{3}$")] = None,
    q: Annotated[str | None, Query(max_length=80)] = None,
    limit: Limit = 48, offset: Offset = 0, *,
    source: FromDishka[GraphParliamentSource],
) -> dict[str, Any]:
    """Members sitting today (`current`), who sat before (`former`) or both,
    by name: in a political group (their current or last), from a country, or
    whose name has `q` in it, accents aside."""
    rows = [texts.member_view(person) for person in source.members()]
    if status != "all":
        rows = [row for row in rows if row["in_office"] == (status == "current")]
    if group:
        rows = [row for row in rows if row["group"] == group]
    if country:
        rows = [row for row in rows if row["country"] == country]
    if q:
        wanted = _folded(q)
        rows = [row for row in rows if wanted in _folded(row["name"])]
    rows.sort(key=lambda row: (_folded(row["name"]), row["person_id"]))
    return {"total": len(rows), "results": rows[offset:offset + limit]}


@router.get("/parliament/votes")
@inject
def parliament_votes(limit: Limit = 20, offset: Offset = 0, lang: Lang = None, *,
                     source: FromDishka[GraphParliamentSource]) -> dict[str, Any]:
    """Roll calls on whole texts, newest first: the result, the procedures and
    laws they belong to, and how each political group voted (its members, by
    the group they sat in that day)."""
    lang = safe_lang(lang)
    total, rows = source.final_votes(limit, offset)
    members = {person["person_id"]: person for person in source.members()}
    return {"total": total, "results": [
        {**texts.vote_view(row["vote"], lang),
         "procedures": texts.procedures_of(row["procedures"], lang),
         "laws": texts.laws_of(row["procedures"], lang),
         "groups": texts.vote_groups(row["vote"], members)} for row in rows]}
