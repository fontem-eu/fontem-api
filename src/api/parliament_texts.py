"""How the Parliament's records read on the site, in the reader's language."""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

from src.data.graph.graph_parliament_source import holds_office

#: "14. Political and media hate speech … (debate)": the item's number on the
#: agenda and the kind of item are not the title.
_NUMBER = re.compile(r"^\d+(?:\.\d+)*\.\s+")
_KIND = re.compile(
    r"\((?:(?:topical |joint )?debate|continuation(?: of debate)?|short presentation"
    r"|vote|statement by the president)\)$", re.I)
_LAST_PARENTHESIS = re.compile(r"\([^()]*\)$")
#: "***I", "*", "***": which procedure a vote is under, for the minutes' reader.
_PROCEDURE_MARK = re.compile(r"\*{1,3}I{0,3}$")

REPORT_PAGE = "https://www.europarl.europa.eu/doceo/document/{report}_{lang}.html"
MEMBER_PAGE = "https://www.europarl.europa.eu/meps/{lang}/{person_id}"
#: The Legislative Observatory, which speaks English and French.
PROCEDURE_PAGE = "https://oeil.europarl.europa.eu/oeil/{lang}/procedure-file?reference={label}"
EURLEX_PAGE = "https://eur-lex.europa.eu/legal-content/{lang}/TXT/?uri=CELEX:{celex}"


def _without(ending: re.Pattern, text: str) -> str:
    """The text without an ending, whatever space is around it."""
    return ending.sub("", text.rstrip()).rstrip()


def title_of(node: dict[str, Any] | None, lang: str | None) -> str | None:
    """A debate's, vote's or procedure's title in ``lang``, else in English,
    without its number on the agenda and its kind. The kind is recognised in
    English; another language ends in it where the English title does."""
    if not node:
        return None
    english = node.get("title_en") or ""
    shown = (node.get(f"title_{lang}") if lang else None) or english or next(
        (v for k, v in sorted(node.items()) if k.startswith("title_") and v), None)
    if not shown:
        return None
    text = _without(_PROCEDURE_MARK, _NUMBER.sub("", shown))
    if _KIND.search(_without(_PROCEDURE_MARK, english)):
        # "… the repair of goods ***I (debate)": the mark is inside the kind.
        text = _without(_PROCEDURE_MARK, _without(_LAST_PARENTHESIS, text))
    return " ".join(text.split())


def report_url(report_id: str | None, lang: str | None) -> str | None:
    """The official verbatim report's page for a section of it."""
    return REPORT_PAGE.format(report=report_id, lang=(lang or "en").upper()) if report_id else None


def procedure_url(label: str, lang: str | None) -> str:
    """A legislative procedure's file at the Parliament's observatory."""
    return PROCEDURE_PAGE.format(lang="fr" if lang == "fr" else "en", label=label)


def laws_of(procedures: list[dict], lang: str | None) -> list[dict]:
    """The acts a debate's or a vote's procedures produced, each once."""
    acts = {act["celex"]: act for p in procedures for act in p.get("laws") or () if act}
    return [{"celex": celex, "title": title_of(act, lang),
             "url": EURLEX_PAGE.format(lang=(lang or "en").upper(), celex=celex)}
            for celex, act in sorted(acts.items())]


def procedures_of(procedures: list[dict], lang: str | None) -> list[dict]:
    """Number and title of each procedure."""
    return [{"process_id": p["process_id"], "label": p["label"],
             "title": title_of(p.get("title"), lang)} for p in procedures]


def speech_view(speech: dict[str, Any], lang: str | None) -> dict[str, Any]:
    """A speech with the words in the language they were said and, beside
    them, the English the Parliament publishes. Which to show first is the
    page's choice; `translation_origin` says a machine made the English."""
    return {
        "speech_id": speech["speech_id"], "date": speech.get("sitting_date"),
        "kind": speech.get("kind"), "start_time": speech.get("start_time"),
        "language": speech.get("language"), "text": speech.get("text"),
        "text_en": speech.get("text_en"), "translation_origin": speech.get("text_en_origin"),
        "role": speech.get("speaker_role"), "group": speech.get("speaker_group"),
        "report_url": report_url(speech.get("report_id"), lang),
    }


def debate_view(debate: dict[str, Any] | None, lang: str | None) -> dict[str, Any] | None:
    """What identifies a debate on a card."""
    if not debate:
        return None
    return {"debate_id": debate["debate_id"], "date": debate.get("sitting_date"),
            "title": title_of(debate, lang)}


def vote_view(vote: dict[str, Any], lang: str | None) -> dict[str, Any]:
    """A roll call without its voters."""
    return {
        "vote_id": vote["vote_id"], "date": vote.get("sitting_date"),
        "title": title_of(vote, lang), "subject": vote.get("subject"),
        "final": bool(vote.get("final")), "outcome": vote.get("outcome"),
        "votes_for": vote.get("votes_for"), "votes_against": vote.get("votes_against"),
        "votes_abstention": vote.get("votes_abstention"),
    }


def _memberships(person: dict[str, Any], prefix: str) -> list[dict]:
    """The parallel lists of a membership's history, newest first."""
    columns = [person.get(f"{prefix}_{name}") or []
               for name in ("codes", "names", "starts", "ends")]
    return [{"code": code, "name": name or None, "start_date": start, "end_date": end or None}
            for code, name, start, end in reversed(list(zip(*columns)))]


def _membership_on(person: dict[str, Any], prefix: str, day: str) -> dict:
    """The membership a day falls in; empty when they had none."""
    return next((m for m in _memberships(person, prefix) if m["start_date"] <= day
                 and (m["end_date"] is None or day <= m["end_date"])), {})


def speaker_view(person: dict[str, Any], speech: dict[str, Any]) -> dict[str, Any]:
    """Who spoke, as they were that day. A commissioner who sat with a group
    until last year does not speak for it, and a member may have changed
    groups since: the report names the group spoken for, the history of
    their memberships fills in where it does not.

    The role is who they spoke as: a commissioner, the rapporteur. Where the
    report names a group, its "role" only says so again, in as many wordings
    as there are translations ("on behalf of the club PPE")."""
    day = speech.get("sitting_date") or ""
    group, party = _membership_on(person, "group", day), _membership_on(person, "party", day)
    code = speech.get("speaker_group") or group.get("code")
    role = None if speech.get("speaker_group") else speech.get("speaker_role")
    return {
        # Where the Parliament names nobody, what its report prints instead.
        "person_id": person["person_id"], "name": person.get("name") or role,
        "is_member": bool(person.get("is_member")), "country": person.get("country"),
        "group": code, "group_name": group.get("name") if code == group.get("code") else None,
        "party": party.get("code"), "party_name": party.get("name"),
        "role": (role or person.get("role") or "").rstrip(": ") or None,
    }


def groups_of(spoke: list[dict], day: str) -> list[dict]:
    """How many spoke from each group, most first; None, last, for those in
    none: the Commission, the Council and guests."""
    count = Counter(row["spoke_for"] or _membership_on(row["speaker"], "group", day).get("code")
                    for row in spoke)
    return [{"group": group, "speakers": n}
            for group, n in sorted(count.most_common(), key=lambda row: row[0] is None)]


def politician_view(person: dict[str, Any], lang: str | None) -> dict[str, Any]:
    """A politician as their page shows them."""
    member = bool(person.get("is_member"))
    newest = (person.get("mandate_ends") or [None])[-1]
    return {
        "person_id": person["person_id"], "name": person.get("name"), "is_member": member,
        # Sitting today: a mandate that has not ended.
        "in_office": member and newest == "",
        # False for a guest of the Parliament: the page of one who spoke there
        # once, and is no politician, stays out of search engines.
        "public_office": holds_office(person),
        "role": person.get("role"), "country": person.get("country"),
        "group": person.get("group"), "group_name": person.get("group_name"),
        "party": person.get("party"), "party_name": person.get("party_name"),
        "groups": _memberships(person, "group"), "parties": _memberships(person, "party"),
        "source_url": MEMBER_PAGE.format(lang=lang or "en", person_id=person["person_id"])
        if member else None,
    }


# ── The Parliament as a whole ─────────────────────────────────────────


def in_office(person: dict[str, Any]) -> bool:
    """A member sitting today: their newest mandate has not ended."""
    return bool(person.get("is_member")) and (person.get("mandate_ends") or [None])[-1] == ""


def current_term(members: list[dict]) -> dict[str, Any]:
    """The newest term the members' mandates name, and the day it began."""
    terms = [(term, start) for person in members
             for term, start in zip(person.get("mandate_terms") or [],
                                    person.get("mandate_starts") or [])]
    if not terms:
        return {"number": None, "since": None}
    number = max(term for term, _ in terms)
    return {"number": number, "since": min(start for term, start in terms if term == number)}


def member_view(person: dict[str, Any]) -> dict[str, Any]:
    """A member in a list: who, where from, which group and party, and since when."""
    starts = person.get("mandate_starts") or []
    ends = person.get("mandate_ends") or []
    return {
        "person_id": person["person_id"], "name": person.get("name"), "is_member": True,
        "in_office": in_office(person), "country": person.get("country"),
        "group": person.get("group"), "group_name": person.get("group_name"),
        "party": person.get("party"), "party_name": person.get("party_name"),
        "terms": sorted(set(person.get("mandate_terms") or [])),
        "since": starts[0] if starts else None,
        "until": (ends[-1] or None) if ends else None,
    }


def seats(members: list[dict]) -> dict[str, Any]:
    """The seats as they are today: by political group, most first, each with
    its countries and its largest national parties, and by country."""
    sitting = [person for person in members if in_office(person)]
    groups: dict[str, dict] = {}
    for person in sitting:
        code = person.get("group") or ""
        group = groups.setdefault(code, {"code": code or None, "name": person.get("group_name"),
                                         "seats": 0, "countries": set(), "parties": Counter()})
        group["seats"] += 1
        group["countries"].add(person.get("country"))
        group["parties"][(person.get("party") or "", person.get("party_name") or "")] += 1
    total = len(sitting)
    by_group = [{
        "code": g["code"], "name": g["name"], "seats": g["seats"],
        "share": round(g["seats"] / total, 4) if total else 0,
        "countries": len(g["countries"] - {None}),
        "parties": [{"code": code or None, "name": name or None, "seats": n}
                    for (code, name), n in g["parties"].most_common(5)],
    } for g in sorted(groups.values(), key=lambda g: (-g["seats"], g["code"] or ""))]
    countries = Counter(person.get("country") for person in sitting if person.get("country"))
    return {"total": total, "groups": by_group,
            "countries": [{"country": c, "seats": n} for c, n in countries.most_common()]}


def vote_groups(vote: dict[str, Any], members: dict[str, dict]) -> list[dict]:
    """How each political group voted in a roll call: its members' votes for,
    against and abstaining, by the group they sat in that day; groups with the
    most votes first, those of members in no group last."""
    day = vote.get("sitting_date") or ""
    tally: dict[str | None, Counter] = {}
    for side in ("for", "against", "abstention"):
        for person_id in vote.get(f"voters_{side}") or []:
            person = members.get(person_id)
            code = _membership_on(person, "group", day).get("code") if person else None
            tally.setdefault(code, Counter())[side] += 1
    rows = [{"group": code, "for": c["for"], "against": c["against"],
             "abstention": c["abstention"]} for code, c in tally.items()]
    return sorted(rows, key=lambda r: (r["group"] is None,
                                       -(r["for"] + r["against"] + r["abstention"]),
                                       r["group"] or ""))
