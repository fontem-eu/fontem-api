"""What the registers and the notices say a company is, across its records.

A company is often several records joined by SAME_AS: GLEIF's (its LEI, legal
form, register and addresses), a national register's (its number, activity code,
share capital, size), the notices' (the towns, regions and websites tenders give
for it), a market's. Each says something the others do not, and the page shows
all of it: every distinct value of each fact, the page's own record first.

GLEIF's codes are named (src/data/gleif_codes.py): legal form ``2HBR`` is a German
GmbH, register ``RA000463`` the Dutch Chamber of Commerce's Handelsregister.

A sole trader is a person. Their street address is left out (the town and the
country stay), as are the postcodes the notices give.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from src.data.gleif_codes import legal_form, register

#: Records of one company read at most (as company_ownership.CLASS_LIMIT).
CLASS_LIMIT = 50

#: Every property read: the page shows each one it finds.
FIELDS = (
    "gmr_id", "name", "aliases", "country", "lei", "historic_leis", "vat", "cik",
    "registered_as", "registered_at", "jurisdiction", "legal_form", "entity_kind",
    "registration_status", "active", "entity_creation_date", "struck_off_date",
    "activity_code", "share_capital", "share_capital_currency", "size_category",
    "address", "postal_code", "city", "region", "hq_address", "hq_postal_code", "hq_city",
    "hq_region", "hq_country", "nuts", "notice_cities", "notice_postal_codes", "notice_nuts",
    "notice_size", "notice_email_domains", "notice_websites", "notice_listed",
    "notice_owner_countries", "notice_natural_person",
)

FACTS = f"""
CALL () {{
  MATCH (c:Company {{gmr_id: $gid}}) RETURN c
  UNION
  MATCH (c:InvestmentFund {{gmr_id: $gid}}) RETURN c
}}
WITH c LIMIT 1
CALL apoc.path.subgraphNodes(c, {{relationshipFilter: 'SAME_AS', maxLevel: 3,
                                  limit: {CLASS_LIMIT}}}) YIELD node
WITH c, node WHERE node:Company OR node:InvestmentFund
WITH c, node ORDER BY node = c DESC, node.gmr_id
RETURN c.name AS name, collect(node {{{", ".join("." + f for f in FIELDS)}}}) AS records
"""

#: A record says the company is a person.
PERSON_KINDS = ("NATURAL_PERSON", "SOLE_PROPRIETOR")


def _day(value) -> str | None:
    """A date as the day it names (a time, if any, dropped as written)."""
    if value is None:
        return None
    text = value.iso_format() if hasattr(value, "iso_format") else str(value)
    return text[:10] or None


def _values(records: list[dict], key: str) -> list:
    """Every distinct value of a property across the records, lists flattened, in order."""
    out: list = []
    for rec in records:
        value = rec.get(key)
        for v in value if isinstance(value, list) else [value]:
            if v not in (None, "") and v not in out:
                out.append(v)
    return out


def _key(text: str) -> str:
    """A spelling's letters and digits, without case or accents."""
    plain = unicodedata.normalize("NFKD", text)
    letters = "".join(c for c in plain if not unicodedata.combining(c))
    return re.sub(r"[\W_]+", "", letters).casefold()


def _spellings(values: list, *, besides: str | None = None) -> list:
    """Names or towns once each, however their case, accents and punctuation differ;
    the first spelling kept."""
    seen = {_key(besides)} if besides else set()
    out = []
    for v in values:
        k = _key(str(v))
        if k and k not in seen:
            seen.add(k)
            out.append(v)
    return out


def _flag(records: list[dict], key: str) -> bool | None:
    """True if any record says so, False if all that say anything say not."""
    found = _values(records, key)
    return None if not found else any(bool(v) for v in found)


def _distinct(items: list[dict]) -> list[dict]:
    out: list[dict] = []
    for item in items:
        if any(item.values()) and item not in out:
            out.append(item)
    return out


def is_person(records: list[dict]) -> bool:
    """Whether a record says this company is a person (a sole trader)."""
    return (any(k in PERSON_KINDS for k in _values(records, "entity_kind"))
            or _flag(records, "notice_natural_person") is True)


#: The two addresses a record can give: (kind, property prefix, country property).
_PLACES = (("legal", "", "country"), ("hq", "hq_", "hq_country"))


def _addresses(records: list[dict], person: bool) -> list[dict]:
    """Every distinct address the records give; a head office at the legal address once."""
    out: list[dict] = []
    seen: set[tuple] = set()
    for rec in records:
        for kind, prefix, country in _PLACES:
            place = (None if person else rec.get(f"{prefix}address"),
                     None if person else rec.get(f"{prefix}postal_code"),
                     rec.get(f"{prefix}city"), rec.get(f"{prefix}region"), rec.get(country))
            if not any(place[:3]) or place in seen:
                continue
            seen.add(place)
            out.append(dict(zip(("street", "postal_code", "city", "region", "country"), place),
                            kind=kind))
    return out


def _registrations(records: list[dict]) -> list[dict]:
    return _distinct([{"number": rec.get("registered_as"),
                       "register": register(rec.get("registered_at"))}
                      for rec in records if rec.get("registered_as") or rec.get("registered_at")])


def _share_capital(records: list[dict]) -> list[dict]:
    return _distinct([{"amount": float(rec["share_capital"]),
                       "currency": rec.get("share_capital_currency")}
                      for rec in records if rec.get("share_capital") is not None])


def facts(records: list[dict], name: str | None, lang: str | None = None) -> dict[str, Any]:
    """The facts of a company's records, each with every distinct value."""
    person = is_person(records)
    names = _spellings(_values(records, "name") + _values(records, "aliases"), besides=name)
    return {
        "records": len(records),
        "person": person,
        "countries": _values(records, "country"),
        "identifiers": {
            "lei": _values(records, "lei"),
            "former_leis": [x for x in _values(records, "historic_leis")
                            if x not in _values(records, "lei")],
            "vat": _values(records, "vat"),
            "cik": _values(records, "cik"),
            "registrations": _registrations(records),
        },
        "legal": {
            "legal_forms": _distinct([legal_form(v, lang)
                                      for v in _values(records, "legal_form")]),
            "jurisdictions": _values(records, "jurisdiction"),
            "kinds": _values(records, "entity_kind"),
            "lei_status": _values(records, "registration_status"),
            "active": _values(records, "active"),
            "founded": list(dict.fromkeys(filter(None, (
                _day(v) for v in _values(records, "entity_creation_date"))))),
            "struck_off": list(dict.fromkeys(filter(None, (
                _day(v) for v in _values(records, "struck_off_date"))))),
        },
        "activity": {
            "codes": _values(records, "activity_code"),
            "share_capital": _share_capital(records),
            "size": _values(records, "size_category"),
            "nuts": _values(records, "nuts"),
        },
        "addresses": _addresses(records, person),
        "names": names,
        "notices": {
            "cities": _spellings(_values(records, "notice_cities")),
            "postal_codes": [] if person else _values(records, "notice_postal_codes"),
            "nuts": _values(records, "notice_nuts"),
            "sizes": _values(records, "notice_size"),
            "email_domains": _values(records, "notice_email_domains"),
            "websites": _values(records, "notice_websites"),
            "listed": _flag(records, "notice_listed"),
            "owner_countries": _values(records, "notice_owner_countries"),
        },
    }


def company_facts(session, gmr_id: str, lang: str | None = None) -> dict[str, Any] | None:
    """A company's facts over its SAME_AS class; None if there is no such company."""
    row = session.run(FACTS, gid=gmr_id).single()
    if row is None or not row["records"]:
        return None
    return {"gmr_id": gmr_id, "name": row["name"],
            **facts([dict(r) for r in row["records"]], row["name"], lang)}
