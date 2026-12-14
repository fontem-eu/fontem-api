"""One TED notice's XML as the rows of the ``ted`` schema.

Pure: XML in, rows out, so a pool of processes can do it.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterator

from eforms.document import document
from eforms.models import Notice, Organization
from eforms.parser import parse

from src.etl import gmr_id
from src.services.location_service import LocationService

NOTICE_COLUMNS = (
    "notice_id", "publication_number", "version", "published", "dispatched", "stage", "type",
    "form", "country", "procedure_id", "refers_to", "cpv", "language", "title", "doc")
PARTY_COLUMNS = (
    "notice_id", "ref", "roles", "name", "name_clean", "name_record_id", "country", "number",
    "number_scheme", "town", "postcode", "nuts", "street", "website", "email_domain", "size",
    "listed", "natural_person", "owner_countries")

#: A notice's place in a procurement, by the code list eForms takes its type
#: from (NoticeTypeCode/@listName) and by TED_EXPORT's document type
#: (TD_DOCUMENT_TYPE/@CODE).
EFORMS_STAGES = {
    "planning": "planning", "consultation": "planning", "competition": "call",
    "dir-awa-pre": "direct_award", "result": "award", "cont-modif": "modification",
    "completion": "completion", "change": "correction"}
LEGACY_STAGES = {
    "0": "planning", "P": "planning", "6": "planning",
    "A": "call", "M": "call", "O": "call", "I": "call", "3": "call", "4": "call", "5": "call",
    "C": "call", "D": "call", "H": "call", "Y": "call", "F": "call",
    "7": "award", "J": "award", "R": "award", "E": "award",
    "K": "modification", "V": "direct_award", "1": "correction", "2": "correction"}

_OJ_REFERENCE = re.compile(r"^(\d{4})/S \d{1,3}-(\d{1,8})$")
_PUBLICATION = re.compile(r"^\d{1,8}-\d{4}$")
_VERSIONED_ID = re.compile(r"^([0-9a-f-]{36})-\d+$")
_GERMAN = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "ae", "Ö": "oe", "Ü": "ue",
                         "ß": "ss"})
_DAY = re.compile(r"^(?:19|20)\d\d-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])")


@dataclass
class Rows:
    """A notice's row and its organisations' rows, in column order."""

    notice: tuple
    parties: list[tuple] = field(default_factory=list)

    @property
    def key(self) -> str:
        """The notice id."""
        return self.notice[0]

    @property
    def version(self) -> int:
        """eForms republishes a notice under its id; 0 for legacy notices."""
        return self.notice[2]


def clean_name(value: str | None) -> str | None:
    """A name as the graph compares names: apoc.text.clean, which fills
    ``name_clean`` there (the consolidator's eval/clean.py checks this copy
    against it)."""
    if not value:
        return None
    folded = unicodedata.normalize("NFKD", value.translate(_GERMAN))
    kept = (c for c in folded if not unicodedata.combining(c))
    return "".join(c for c in "".join(kept).lower() if c.isalnum()) or None


def plain_reference(value: str | None) -> str | None:
    """A notice named in any of TED's ways, in one: "2019/S 200-484950" and
    "00484950-2019" are 484950-2019; a notice id loses its version."""
    value = " ".join((value or "").split())
    if match := _OJ_REFERENCE.match(value):
        value = f"{match[2]}-{match[1]}"
    if _PUBLICATION.match(value):
        return value.lstrip("0")
    if match := _VERSIONED_ID.match(value):
        return match[1]
    return value or None


def _day(value: str | None) -> str | None:
    return value[:10] if value and _DAY.match(value) else None


def _under(node: Any, key: str) -> Iterator[Any]:
    """Every value held under ``key`` anywhere in a document."""
    if isinstance(node, dict):
        for name, value in node.items():
            if name == key:
                yield from value if isinstance(value, list) else [value]
            yield from _under(value, key)
    elif isinstance(node, list):
        for value in node:
            yield from _under(value, key)


def _plain(value: Any) -> str | None:
    """The text of a document value, qualified or not."""
    if isinstance(value, dict):
        value = value.get("#")
    return value if isinstance(value, str) else None


def _title(notice: Notice, doc: dict) -> str | None:
    """The title; the forms of 2011-2016 call it TITLE_CONTRACT."""
    return notice.title or next(filter(None, map(_plain, _under(doc, "TITLE_CONTRACT"))), None)


def _references(doc: dict) -> list[str]:
    """The notices this one names: its call, its framework, what it changes."""
    said = [v for key in ("ChangedNoticeIdentifier", "NOTICE_NUMBER_OJ") for v in _under(doc, key)]
    for key, number in (("NoticeDocumentReference", "ID"), ("REF_NOTICE", "NO_DOC_OJS")):
        said += [v for held in _under(doc, key) for v in _under(held, number)]
    named = (plain_reference(_plain(v)) for v in said)
    return list(dict.fromkeys(r for r in named if r and any(c.isdigit() for c in r)))


def _type(doc: dict) -> tuple[str, str | None, str | None]:
    """(stage, type, form): award, "can-standard", "eforms-sdk-1.13"; or
    award, "7", "R2.0.9.S04.E01"."""
    code = doc.get("NoticeTypeCode")
    if code is not None:
        group = code.get("@listName") if isinstance(code, dict) else None
        return (EFORMS_STAGES.get(group or "", "other"), _plain(code),
                _plain(doc.get("CustomizationID")))
    kind = next(_under(doc, "TD_DOCUMENT_TYPE"), None)
    letter = kind.get("@CODE") if isinstance(kind, dict) else None
    form = next((str(key) for section in _under(doc, "FORM_SECTION") if isinstance(section, dict)
                 for key in section if key != "NOTICE_UUID"), None)
    return LEGACY_STAGES.get(letter or "", "other"), letter, form


def _party(notice_id: str, org: Organization) -> tuple:
    number = org.legal_id.value if org.legal_id else None
    return (
        notice_id, org.org_id, list(org.roles), org.name or None, clean_name(org.name),
        gmr_id.from_name(org.country or "XX", org.name or "UNKNOWN"),
        LocationService.to_alpha3(org.country), number,
        org.legal_id.scheme_name if org.legal_id else None, org.city, org.postal_zone, org.nuts,
        None if org.natural_person else org.street, org.website, org.email_domain, org.size,
        org.listed, org.natural_person, list(org.owner_countries) or None)


def _key(notice: Notice, doc: dict) -> str | None:
    """The id the graph knows the notice by (load_ted_contracts.notice_key)."""
    if "FORM_SECTION" in doc or "CODED_DATA_SECTION" in doc:
        return notice.publication_number or notice.notice_id or None
    return notice.notice_id or None


def read(xml: bytes) -> Rows | None:
    """The notice's rows; None for a document that names no notice."""
    doc, notice = document(xml), parse(xml)
    key = _key(notice, doc)
    if not key:
        return None
    stage, kind, form = _type(doc)
    buyer = notice.buyer()
    version = notice.notice_version or ""
    text = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
    row = (
        key, plain_reference(notice.publication_number), int(version) if version.isdigit() else 0,
        _day(notice.publication_date), _day(notice.dispatch_date) or _day(notice.issue_date),
        stage, kind, form, LocationService.to_alpha3(buyer.country) if buyer else None,
        notice.procedure_id, _references(doc) or None, notice.cpv_main, notice.notice_language,
        _title(notice, doc), text)
    rows = Rows(tuple(map(_storable, row)))
    rows.parties = [tuple(map(_storable, _party(key, org)))
                    for org in notice.organizations.values()]
    return rows


def _storable(value: Any) -> Any:
    """PostgreSQL's text takes no NUL, plain or escaped in JSON."""
    if isinstance(value, str) and ("\x00" in value or "\\u0000" in value):
        return value.replace("\x00", "").replace("\\u0000", "")
    return value


def read_many(documents: list[bytes]) -> tuple[list[Rows], int]:
    """(the rows of each readable notice, how many could not be read)."""
    out, unreadable = [], 0
    for xml in documents:
        try:
            rows = read(xml)
        except Exception:  # noqa: BLE001  pylint: disable=broad-except
            rows = None
        if rows is None:
            unreadable += 1
        else:
            out.append(rows)
    return out, unreadable
