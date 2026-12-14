"""The Parliament's records as event payloads. No network, no state.

A sitting names people by number, agenda items by id and procedures by
process number, so every link here is an identifier the source states.
"""
from __future__ import annotations

import html
import logging
import re
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable

from fontem_event_schemas import builders

logger = logging.getLogger(__name__)

_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
_PROCESS_ID = re.compile(r"/proc/(\d{4}-\d{4}[A-Z]?)$")
_OFFICIAL = re.compile(r"^[a-z]{2}$")
#: 'A9-0045/2022' or 'RC-B9-0425/2021', the citable form of a plenary
#: document, whose id is A-9-2022-0045 or RC-9-2021-0425.
_DOCUMENT = re.compile(r"\b(RC-B|A|B|C)(\d{1,2})-(\d{4})/(\d{4})\b")

#: Between the two of whatever a shared procedure number has two of.
_BOTH = " / "

#: The API's three-letter language codes, as the two letters its texts use.
LANGUAGES = {
    "BUL": "bg", "CES": "cs", "DAN": "da", "DEU": "de", "ELL": "el", "ENG": "en",
    "SPA": "es", "EST": "et", "FIN": "fi", "FRA": "fr", "GLE": "ga", "HRV": "hr",
    "HUN": "hu", "ITA": "it", "LIT": "lt", "LAV": "lv", "MLT": "mt", "NLD": "nl",
    "POL": "pl", "POR": "pt", "RON": "ro", "SLK": "sk", "SLV": "sl", "SWE": "sv",
}

#: Contributions by the API's activity type. Everything else under an agenda
#: item is procedure ("The sitting was suspended at 12.14").
KINDS = {
    "PLENARY_DEBATE_SPEECH": "speech",
    "PLENARY_DEBATE_WRITTEN_STATEMENT": "written_statement",
    "VOTE_EXPLANATION_ORAL": "vote_explanation",
}
#: How a report prints whoever is in the chair, in the languages it has done
#: so: 'Der Präsident', 'Puhemies', 'Elnök asszony'. The whole printed name,
#: so a member whose name begins like a title is not one.
_CHAIR = re.compile(
    r"(?:the |der |die |le |la |el |il )?(?:president|präsident(?:in)?|président(?:e)?"
    r"|president[ea]|przewodnicząc[ay]|predsedajúc[ia]|predsed(?:a|níčka)|předsed(?:a|kyně|ající)"
    r"|puhemies|priekšsēdētāj[sa]|sēdes vadītāj[sa]|πρ[όο]εδρος|pre[şș]edint[ea]"
    r"|elnök(?: asszony| úr)?"
    r"|formand(?:en)?|talmannen|voorzitter|predsjedni(?:k|ca)|predsedni(?:k|ca)|pirminink(?:as|ė)"
    r"|posėdžio pirminink(?:as|ė)|председател(?:ят|ката)?|eesistuja|an t-uachtarán"
    r"|il-president)\.?",
    re.I)
#: What a roll call on a whole text is called, in a vote's subject or, until
#: 2023, at the end of its label.
_WHOLE_TEXT = re.compile(
    r"\((?:text )?as a whole\)|provisional agreement|joint text|single vote", re.I)
_A_TEXT = re.compile(
    r"motion for (?:a )?resolution|(?:commission|council) (?:proposal|draft|position)"
    r"|draft (?:council|commission|parliament)|proposal for a|draft recommendation", re.I)
#: What names a part of a text instead.
_A_PART = re.compile(
    r"\bam\b|amendments?\b|§|\brecitals?\b|\barticles?\b|\bannex|\bcitations?\b"
    r"|\bafter\b|\bbefore\b|\bparagraph|\brejection\b|\brequest\b", re.I)
_OUTCOMES = {"ADOPTED": "adopted", "REJECTED": "rejected", "LAPSED": "lapsed"}


def _list(value: Any) -> list:
    """The API gives one value bare and several as a list."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _only(value: Any) -> Any:
    """A value the source states once; None where it states several."""
    values = _list(value)
    return values[0] if len(values) == 1 else None


def _tail(uri: Any) -> str:
    """The last segment of an identifier, given bare or as an object."""
    if isinstance(uri, dict):
        uri = uri.get("id")
    return str(uri or "").rsplit("/", 1)[-1]


def _tails(value: Any) -> list[str]:
    return [tail for tail in map(_tail, _list(value)) if tail]


def _types(record: dict) -> list[str]:
    return _tails(record.get("had_activity_type"))


def _process_ids(*values: Any) -> list[str]:
    """The process numbers among the things a record belongs to."""
    found = set()
    for value in values:
        for item in _list(value):
            uri = item.get("id") if isinstance(item, dict) else item
            if match := _PROCESS_ID.search(str(uri or "")):
                found.add(match[1])
    return sorted(found)


def _titles(label: dict | None, every: bool = False) -> dict[str, str]:
    """One title per language; where the API has two, the first, or both."""
    out = {}
    for lang, title in (label or {}).items():
        found = [html.unescape(t).strip() for t in _list(title) if t and t.strip()]
        if found and _OFFICIAL.match(lang):
            out[lang] = _BOTH.join(found) if every else found[0]
    return out


# ── Verbatim text ─────────────────────────────────────────────────────


def _plain(element: ET.Element | None) -> str:
    return " ".join("".join(element.itertext()).split()) if element is not None else ""


@dataclass
class Fragment:
    """One language's version of a contribution."""
    lang_tag: str
    speaker: str
    role: str
    group: str
    text: str

    @property
    def translated(self) -> bool:
        """Tagged as a translation: fr-t-en-mtec is French into English by
        the Commission's machine translation. Older reports carry no tags."""
        return "-t-" in self.lang_tag


def parse_fragment(xml: str) -> Fragment:
    """The words, one paragraph per line, without who said them. Remarks of
    the report itself ('(Applause)') are <communication> and left out."""
    root = ET.fromstring(xml)
    spoken = [el for el in root if el.tag in ("speech", "question", "answer")]
    first = spoken[0] if spoken else root
    head = first.find("from")
    head = head if head is not None else ET.Element("from")
    role = ", ".join(filter(None, (_plain(head.find("role")), _plain(head.find("process")))))
    group = head.find("organization")
    if group is None:
        group = head.find("role/organization")
    paragraphs = (_plain(p) for el in spoken for p in el.iterfind("blockContainer/p"))
    return Fragment(
        lang_tag=first.get(_XML_LANG) or "", speaker=_plain(head.find("person")),
        role=role, group=_plain(group), text="\n".join(p for p in paragraphs if p))


def _original_language(work: dict, fragments: dict[str, str]) -> str | None:
    """The two letters of the language it was made in, if its text is there."""
    for code in _tails(work.get("originalLanguage")):
        if (lang := LANGUAGES.get(code)) in fragments:
            return lang
    return None


# ── One sitting ───────────────────────────────────────────────────────


@dataclass
class Sitting:
    """The payloads of one sitting, and who and what they refer to."""
    debates: list[dict] = field(default_factory=list)
    speeches: list[dict] = field(default_factory=list)
    votes: list[dict] = field(default_factory=list)
    #: name, role and group of each speaker as this report prints them
    speakers: dict[str, dict[str, str]] = field(default_factory=dict)
    skipped: Counter = field(default_factory=Counter)

    @property
    def person_ids(self) -> set[str]:
        """Everyone who spoke or voted."""
        sides = ("voters_for", "voters_against", "voters_abstention",
                 "corrected_to_for", "corrected_to_against", "corrected_to_abstention")
        return set(self.speakers) | {
            person for vote in self.votes for side in sides for person in vote.get(side, ())}

    @property
    def process_ids(self) -> set[str]:
        """Every procedure debated or voted on."""
        return {p for record in (*self.debates, *self.votes)
                for p in record.get("procedure_ids", ())}


def agenda_process_ids(raw: dict) -> set[str]:
    """Procedures on the sitting's agenda, needed before its votes are read:
    an older vote names only the document, and the procedure lists those."""
    return {p for record in (*raw["activities"], *raw["votes"])
            for p in _process_ids(record.get("inverse_consists_of"))}


def documents_by_procedure(procedures: Iterable[dict]) -> dict[str, str]:
    """Document id -> process number, where exactly one procedure has it."""
    owners: dict[str, set[str]] = {}
    for procedure in procedures:
        for doc in _tails(procedure.get("created_a_realization_of")):
            owners.setdefault(doc, set()).add(procedure["process_id"])
    return {doc: next(iter(ids)) for doc, ids in owners.items() if len(ids) == 1}


class Agenda:
    """Which agenda item a speech was made under.

    The speech's own report section decides. What the items list is only the
    fallback, and only where one item lists it: for 28 April 2026 the API
    blends two numberings of the agenda a step apart, so each item lists its
    neighbour's speeches too, and 302 of 461 would have had two debates."""

    def __init__(self, activities: list[dict]) -> None:
        self._by_section: dict[str, dict] = {}
        self._listed: dict[str, list[dict]] = {}
        for item in activities:
            for section in _tails(item.get("recorded_in_a_realization_of")):
                self._by_section.setdefault(section, item)
            for part in _tails(item.get("consists_of")):
                self._listed.setdefault(part, []).append(item)

    def item(self, record: dict) -> dict | None:
        """The item of a speech, or None where the source leaves it open."""
        for work in _list(record.get("recorded_in_a_realization_of")):
            if found := self._by_section.get(_tail(work.get("is_part_of"))):
                return found
        return _only(self._listed.get(record["activity_id"]))


def parse_sitting(raw: dict, documents: dict[str, str]) -> Sitting:
    """Debates, speeches and roll-call votes of one sitting."""
    out = Sitting()
    agenda = Agenda(raw["activities"])
    used: dict[str, dict] = {}
    for record in raw["speeches"]:
        kind = next((KINDS[t] for t in _types(record) if t in KINDS), None)
        if kind is None:
            out.skipped.update(t for t in _types(record) or ["untyped"])
            continue
        item = agenda.item(record)
        speech = _speech(record, kind, item, out)
        if speech:
            out.speeches.append(speech)
            if item:
                used[item["activity_id"]] = item
    if raw.get("broken"):
        out.skipped["not served by the API"] = len(raw["broken"])
    out.debates = [_debate(item) for _, item in sorted(used.items())]
    out.votes = _votes(raw, documents, out.skipped)
    return out


def _debate(item: dict) -> dict:
    """An agenda item. Times stated twice are another item's too: left out."""
    report = next((r for r in _tails(item.get("recorded_in_a_realization_of"))
                   if r.startswith("CRE-")), None)
    return builders.upsert_debate(
        debate_id=item["activity_id"], sitting_date=item["activity_date"],
        kind=next(iter(_types(item)), None), titles=_titles(item.get("activity_label")),
        start_time=_only(item.get("activity_start_date")),
        end_time=_only(item.get("activity_end_date")),
        procedure_ids=_process_ids(item.get("inverse_consists_of")), report_id=report)


def _speech(record: dict, kind: str, item: dict | None, out: Sitting) -> dict | None:
    """The contribution, or None (counted) when a part it needs is missing."""
    work = next((w for w in _list(record.get("recorded_in_a_realization_of"))
                 if w.get("api:xmlFragment")), None)
    participation = next(iter(_list(record.get("had_participation"))), {})
    speaker = next(iter(_tails(participation.get("had_participant_person"))), None)
    if work is None or speaker is None:
        out.skipped["without text" if work is None else "without speaker"] += 1
        return None
    fragments = work["api:xmlFragment"]
    language = _original_language(work, fragments)
    if language is None:
        out.skipped["original not among the texts"] += 1
        return None
    original = parse_fragment(fragments[language])
    if not original.text:
        out.skipped["empty"] += 1
        return None
    english = parse_fragment(fragments["en"]) if "en" in fragments else original
    if _CHAIR.fullmatch(original.speaker):
        kind = "chair"
    if kind != "chair" or speaker not in out.speakers:
        out.speakers[speaker] = {"name": original.speaker, "role": english.role,
                                 "group": original.group}
    translation = {}
    if language != "en" and "en" in fragments and english.text:
        translation = {"text_en": english.text,
                       "text_en_origin": "machine" if english.translated else "unstated"}
    return builders.upsert_speech(
        speech_id=record["activity_id"], sitting_date=record["activity_date"], kind=kind,
        speaker_id=speaker, speaker_name=original.speaker, speaker_role=english.role,
        speaker_group=original.group, debate_id=item["activity_id"] if item else None,
        start_time=record.get("activity_start_date"), end_time=record.get("activity_end_date"),
        position=work.get("numbering"), language=language, text=original.text,
        report_id=_tail(work.get("is_part_of")) or None, **translation)


# ── Votes ─────────────────────────────────────────────────────────────


def _procedures_by_agenda_point(activities: list[dict]) -> dict[str, list[str]]:
    """The point of the order of business an item carried out ('OJ-ITM-V-106')
    -> its procedures. The vote results name the same point."""
    return {point: process_ids for item in activities for point in _tails(item.get("executed"))
            if (process_ids := _process_ids(item.get("inverse_consists_of")))}


def _votes(raw: dict, documents: dict[str, str], skipped: Counter) -> list[dict]:
    items = {item["activity_id"]: item for item in raw["votes"]}
    points = _procedures_by_agenda_point(raw["activities"])
    out = []
    for decision in raw["decisions"]:
        if "ROLLCALL" not in _tail(decision.get("decision_method")):
            continue
        if decision.get("number_of_votes_favor") is None:
            skipped["roll call without a count"] += 1   # lapsed, never taken
            continue
        item = next((items[p] for p in _tails(decision.get("inverse_consists_of"))
                     if p in items), {})
        out.append(_vote(decision, item, documents, points))
    for vote in _final_votes(out):
        vote["final"] = True
    return out


def _on_whole_text(label: str) -> bool:
    return bool(_WHOLE_TEXT.search(label)
                or (_A_TEXT.search(label) and not _A_PART.search(label)))


def _final_votes(votes: list[dict]) -> list[dict]:
    """The votes on a whole text, nine in ten being on an amendment.

    With vote items (2024 on), one per item: the last that says it is on the
    whole text, else the last unless it is on a part (a referral back, say,
    ends an item without a final vote). Before that a vote has only its
    label, and the label decides."""
    by_item: dict[str, list[dict]] = {}
    final = []
    for vote in votes:
        if "item_id" in vote:
            by_item.setdefault(vote["item_id"], []).append(vote)
        elif _on_whole_text(vote.get("titles", {}).get("en", "")):
            final.append(vote)
    for members in by_item.values():
        members.sort(key=lambda v: v.get("voted_at", ""))
        whole = [v for v in members if _on_whole_text(v.get("subject", ""))]
        if whole:
            final.append(whole[-1])
        elif not _A_PART.search(members[-1].get("subject", "")):
            final.append(members[-1])
    return final


def _cited_documents(label: str | None) -> list[str]:
    """Ids of the documents a vote's label cites. Until 2023 or so the label
    ('A9-0045/2022 - Cyrus Engerer - Commission Proposal') is the only place
    a decision says what was voted on."""
    plain = (label or "").replace("\u2011", "-").replace("\u2013", "-")
    return [f"{kind.removesuffix('-B')}-{term}-{year}-{number}"
            for kind, term, number, year in _DOCUMENT.findall(plain)]


def _vote(decision: dict, item: dict, documents: dict[str, str],
          points: dict[str, list[str]]) -> dict:
    process_ids = _process_ids(item.get("inverse_consists_of")) or sorted(
        {p for point in _tails(item.get("executed")) for p in points.get(point, ())})
    if not process_ids:
        voted_on = (*_tails(item.get("based_on_a_realization_of")),
                    *_tails(decision.get("decided_on_a_realization_of")),
                    *_cited_documents(_titles(decision.get("activity_label")).get("en")))
        process_ids = sorted({documents[doc] for doc in voted_on if doc in documents})
    titles = _titles(item.get("activity_label")) or _titles(decision.get("activity_label"))
    subject = (_titles(decision.get("referenceText")).get("en")
               or _titles(decision.get("headingLabel")).get("en"))
    return builders.upsert_parliament_vote(
        vote_id=decision["activity_id"], sitting_date=decision["activity_date"],
        voted_at=decision.get("activity_start_date"), item_id=item.get("activity_id"),
        titles=titles, subject=subject,
        outcome=_OUTCOMES.get(_tail(decision.get("decision_outcome")), "other"),
        votes_for=decision["number_of_votes_favor"],
        votes_against=decision.get("number_of_votes_against") or 0,
        votes_abstention=decision.get("number_of_votes_abstention") or 0,
        voters_for=sorted(_tails(decision.get("had_voter_favor"))),
        voters_against=sorted(_tails(decision.get("had_voter_against"))),
        voters_abstention=sorted(_tails(decision.get("had_voter_abstention"))),
        corrected_to_for=sorted(_tails(decision.get("had_voter_intended_favor"))),
        corrected_to_against=sorted(_tails(decision.get("had_voter_intended_against"))),
        corrected_to_abstention=sorted(_tails(decision.get("had_voter_intended_abstention"))),
        procedure_ids=process_ids)


# ── People and procedures ─────────────────────────────────────────────


#: The memberships that are a political affiliation, and the field each fills.
_AFFILIATIONS = {"EU_POLITICAL_GROUP": "groups", "NATIONAL_POLITICAL_GROUP": "national_parties"}


def affiliation_ids(member: dict) -> set[str]:
    """Numbers of the political groups and parties a member's record names."""
    return {_tail(m["organization"]) for m in _list(member.get("hasMembership"))
            if _tail(m.get("membershipClassification")) in _AFFILIATIONS}


def _period(membership: dict) -> dict:
    during = membership.get("memberDuring") or {}
    return {k: v for k, v in (("start_date", during.get("startDate")),
                              ("end_date", during.get("endDate"))) if v}


def parse_member(member: dict, bodies: dict[str, dict]) -> dict:
    """A member as UpsertPolitician: name, country, mandates, political
    groups and national parties. The record's birth date, address, e-mail and
    accounts are not taken."""
    mandates: list[dict] = []
    affiliations: dict[str, list[dict]] = {field: [] for field in _AFFILIATIONS.values()}
    for m in _list(member.get("hasMembership")):
        period = _period(m)
        if "start_date" not in period:
            continue
        term = re.fullmatch(r"ep-(\d+)", _tail(m.get("organization")))
        country = next(iter(_tails(m.get("represents"))), None)
        if term and country:
            mandates.append({"term": int(term[1]), "country": country, **period})
        elif (body := bodies.get(_tail(m.get("organization")))) and \
                (kind := _AFFILIATIONS.get(_tail(m.get("membershipClassification")))):
            names = _titles(body.get("prefLabel"))
            name = names.get("en") or next(iter(names.values()), None)
            affiliations[kind].append(
                {"code": body["label"], **({"name": name} if name else {}), **period})
    mandates.sort(key=lambda m: m["start_date"])
    for memberships in affiliations.values():
        memberships.sort(key=lambda m: m["start_date"])
    given, family = member.get("givenName"), member.get("familyName")
    return builders.upsert_politician(
        person_id=member["identifier"],
        name=" ".join(filter(None, (given, family))) or member["label"],
        given_name=given, family_name=family, is_member=True,
        country=mandates[-1]["country"] if mandates else None,
        mandates=mandates, **affiliations)


def other_speaker(person_id: str, printed: dict[str, str]) -> dict:
    """A commissioner, minister or guest: only what the report prints."""
    return builders.upsert_politician(
        person_id=person_id, name=printed["name"], is_member=False, role=printed["role"])


def parse_procedure(procedure: dict, celexes: list[str] | None) -> dict:
    """A procedure as UpsertLegislativeProcedure, with the law it produced.

    A number is not always one procedure: 2025/0803 is the ECB's statistics
    (CNS) and the appointment of the European Chief Prosecutor (NLE). The API
    merges the two into one record whose lists are in no common order, so
    they cannot be told apart, and the payload names both."""
    labels = _list(procedure["label"])
    return builders.upsert_legislative_procedure(
        process_id=procedure["process_id"], label=_BOTH.join(sorted(labels)),
        procedure_type=_BOTH.join(sorted(_tails(procedure.get("process_type")))),
        titles=_titles(procedure.get("process_title"), every=len(labels) > 1),
        stage=_BOTH.join(sorted(_tails(procedure.get("current_stage")))), act_celexes=celexes)
