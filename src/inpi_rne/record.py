"""One raw record of the register -> what we keep of it.

``hidden`` records may not be republished: nothing but the mark is read.
Officers are kept where they run the company or are partners in it; its
auditors, liquidators and tax agents do neither.
"""
from __future__ import annotations

import datetime as dt
import re
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Any

from src.etl.company_dates import FILLER_DAYS

#: Role codes, worded as the French state's own company directory words them
#: (annuaire-entreprises, search-infra, roles_dirigeants.json, MIT licence).
#: "Autre" (99, a tenth of the entries): see ``UNSPECIFIED``.
RUNS = {
    "11": "Membre", "28": "Gérant et associé indéfiniment et solidairement responsable",
    "29": "Gérant et associé indéfiniment responsable", "30": "Gérant",
    "51": "Président du conseil d’administration", "52": "Président du directoire",
    "53": "Directeur Général", "55": "Dirigeant à l’étranger d’une personne morale étrangère",
    "56": "Dirigeant en France d’une personne morale étrangère",
    "60": "Président du conseil d’administration et directeur général",
    "61": "Président du conseil de surveillance", "63": "Membre du directoire",
    "64": "Membre du conseil de surveillance", "65": "Administrateur",
    "66": "Personne ayant le pouvoir d’engager à titre habituel la société",
    "67": "Personne ayant le pouvoir d’engager l'établissement",
    "69": "Directeur général unique de SA à directoire", "70": "Directeur général délégué",
    "73": "Président de SAS", "110": "Vice-Président", "111": "Vice-Président du Directoire",
    "120": "Vice-Président du Conseil d'Orientation et de Surveillance",
    "121": "Président du Conseil d'Orientation et de Surveillance",
    "122": "Membre du Conseil d'Orientation et de Surveillance",
    "135": "Administrateurs représentant les salariés", "140": "Président de l'EPIC",
    "201": "Dirigeant", "203": "Membre bénéficiant d'un mandat général d'administration",
    "204": "Personne capable d'engager l'entité", "205": "Président", "206": "Directeur",
    "207": "Trésorier", "208": "Secrétaire", "209": "Secrétaire général",
    "210": "Membre du conseil syndical", "211": "Président du conseil syndical",
    "213": "Vice-Président du conseil de surveillance",
    "214": "Personne ayant le pouvoir d’engager à titre habituel l’entité",
    "215": "Personne ayant le pouvoir de représenter l’entité", "216": "Trésorier adjoint",
    "217": "Secrétaire adjoint", "231": "Gouverneur", "232": "Premier sous-gouverneur",
    "233": "Deuxième sous-gouverneur", "234": "Conseiller général",
}
PARTNERS = {
    "23": "Autre associé majoritaire", "28": RUNS["28"], "29": RUNS["29"],
    "41": "Associé unique (qui participe à l’activité EURL)",
    "74": "Associé indéfiniment et solidairement responsable",
    "75": "Associé indéfiniment responsable", "95": "Associé qui participe à la gestion",
    "96": "Associé non salarié", "130": "Associé unique qui récupère le patrimoine",
    "131": "Associé commandité", "132": "Associé commanditaire",
}
#: Code 99, "Autre". In a commercial company (INSEE forms 5...) everyone
#: listed runs it but the auditors, who have codes of their own: LVMH's
#: chairman is filed so. Left out, its board would lack him. In a civil
#: company, where most 99s are, it may be a mere partner: nothing is said.
UNSPECIFIED = "Dirigeant (fonction non précisée au registre)"
_COMMERCIAL = "5"

LEGAL_PERSON, SOLE_TRADER, FARM = "personneMorale", "personnePhysique", "exploitation"
_CURRENCY = {"EURO": "EUR", "EUROS": "EUR", "FRANCS": "FRF", "FRANCS FRANCAIS": "FRF", "F": "FRF"}


#: Words that make a surname with no given name an organisation's, entered as
#: a person: "COMITE INTERPROFESSIONNEL DU VINS DE CHAMPAGNE".
_ORGANISATION = re.compile(
    r"\b(HOLDING|SARL|SAS|SA|SCI|SNC|GIE|SOCIETE|STE|FEDERATION|COMITE|REPRESENTANTE?|REPRESENTEE?|"
    r"MAIRIE|VILLE|COMMUNE|SYNDICAT|ASSOCIATION|DEPARTEMENT|REGION|CHAMBRE|CAISSE|BANQUE|MUTUELLE|"
    r"CONSULTANTS?|CABINET|GROUPE|COMPAGNIE|CIE|ETABLISSEMENTS?|ETS|COOPERATIVE|UNION|FONDATION)\b")
#: What was typed around a surname: a title before it, a spouse after it.
_AROUND = re.compile(r"^(?:MR|MME|MLLE|MONSIEUR|MADAME|MADEMOISELLE)\s+|"
                     r"\s+(?:EPOUSE|EPSE|NEE|VEUVE|VVE)\b.*$", re.I)


def fold(text: str | None) -> str:
    """Upper case, no accents, letters only: how two spellings compare."""
    plain = unicodedata.normalize("NFKD", text or "")
    plain = "".join(c for c in plain if not unicodedata.combining(c)).upper()
    return " ".join("".join(c if c.isalpha() else " " for c in plain).split())


def name_case(text: str | None) -> str:
    """"JEAN-PIERRE D'ORMESSON" -> "Jean-Pierre d'Ormesson"; a name already
    in mixed case is left as it was typed."""
    text = " ".join((text or "").split())
    if text != text.upper():
        return text
    text = re.sub(r"[^\W\d_]+", lambda m: m[0][0] + m[0][1:].lower(), text)
    return re.sub(r"\b(De|Du|Des)\b|\bD(?=['’])", lambda m: m[0].lower(), text)


#: First names the French pair up. The register splits "Jean Pierre" in two
#: as it does "Jean" and a middle name, so these take the next one along.
_PAIRED = frozenset({"JEAN", "MARIE", "ANNE"})


def first_name(given: list[str]) -> str:
    """The name someone goes by, from all their given names in order."""
    given = [g for g in given if fold(g)]
    return " ".join(given[:2] if given and fold(given[0]) in _PAIRED else given[:1])


@dataclass(frozen=True)
class Person:
    """Someone the register names. ``key`` tells them from others of the
    name: surname, first name and month of birth, which two people share
    about once in 7,000 (46 pairs expected among the 323,000 in office at
    the graph's companies, 2026-12-12). It never leaves the loader: ids
    are made from it with a secret (graph.person_id)."""

    key: str = field(repr=False)
    name: str = ""
    first_name: str = ""
    last_name: str = ""
    birth_name: str | None = None
    #: Every given name, folded, and the month of birth: to see one person in
    #: two entries of a record (``_one_person_a_name``). Kept as the key is.
    given: str = field(default="", repr=False)
    month: str = field(default="", repr=False)


@dataclass(frozen=True)
class Officer:
    """One role in the company, held by a person or by a company."""

    roles: tuple[str, ...]
    current: bool
    person: Person | None = None
    siren: str | None = None
    company_name: str | None = None


@dataclass(frozen=True)
class Record:  # pylint: disable=too-many-instance-attributes  # a value record
    """What we keep of one company."""

    siren: str
    kind: str | None
    hidden: bool
    updated_at: str = ""
    facts: dict[str, Any] = field(default_factory=dict)
    officers: tuple[Officer, ...] = ()
    #: The creation date as the first load gave it (graph._mine).
    first_created: str | None = None
    #: A legal person's registered name.
    name: str | None = None


def _day(raw: Any) -> str | None:
    """An ISO day between 1800 and today, or None."""
    try:
        day = dt.date.fromisoformat(str(raw or "")[:10])
    except ValueError:
        return None
    if day.isoformat() in FILLER_DAYS or not dt.date(1800, 1, 1) <= day <= dt.date.today():
        return None
    return day.isoformat()


def _activity(raw: Any) -> str | None:
    """"7022Z" -> "70.22Z", as INSEE writes it and DECP's loader sends it."""
    code = re.sub(r"[^0-9A-Z]", "", str(raw or "").upper())
    return f"{code[:2]}.{code[2:]}" if re.fullmatch(r"\d{4}[A-Z]", code) else None


def _capital(description: dict) -> dict[str, Any]:
    """The stated capital with its currency; neither where either is in doubt."""
    try:
        amount = float(description.get("montantCapital"))
    except (TypeError, ValueError):
        return {}
    said = fold(description.get("deviseCapital"))
    currency = _CURRENCY.get(said, said)
    if not 0 < amount < 1e12 or not re.fullmatch(r"[A-Z]{3}", currency):
        return {}
    return {"share_capital": amount, "share_capital_currency": currency}


def _registered(formality: dict, company: dict) -> str | None:
    """The day it joined the register of the court it is under now."""
    origin = (formality.get("content") or {}).get("natureCreation") or {}
    return _day(origin.get("dateCreation")) or _day(company.get("dateImmat"))


def _struck_off(body: dict) -> str | None:
    """The day it was struck off; None where the register says it keeps the
    registration all the same."""
    ended = body.get("detailCessationEntreprise") or {}
    if ended.get("indicateurMaintienImmatriculationRegistre"):
        return None
    return _day(ended.get("dateRadiation"))


def _facts(formality: dict, body: dict) -> dict[str, Any]:
    """The company itself: activity, capital, dates, seat. Not its legal
    form: the register's is an INSEE code, the graph's (GLEIF) an ELF one.

    It was created when it began its activity. "dateCreation" starts anew
    each time the seat moves to another court: against INSEE's date, for 383
    companies, the year is right for 93% by the one and 82% by the other."""
    identity = body.get("identite") or {}
    company, description = identity.get("entreprise") or {}, identity.get("description") or {}
    address = (body.get("adresseEntreprise") or {}).get("adresse") or {}
    facts = {
        "activity_code": _activity(company.get("codeApe")),
        "entity_creation_date": (_day(company.get("dateDebutActiv"))
                                 or _registered(formality, company)),
        "struck_off_date": _struck_off(body),
        "city": name_case(address.get("commune")), "postal_code": address.get("codePostal"),
        **_capital(description),
    }
    return {k: v for k, v in facts.items() if v not in (None, "")}


def _surname(raw: Any) -> str:
    """"MME GUINOT NEE LEGENDRE" -> "GUINOT"."""
    return _AROUND.sub("", _AROUND.sub("", " ".join(str(raw or "").split())))


def _person(described: dict, siren: str) -> Person | None:
    """None where nobody is named, or an organisation is."""
    family = _surname(described.get("nom"))
    surname = fold(family)
    given = first_name([str(g or "") for g in described.get("prenoms") or []])
    if not surname or (not given and (_ORGANISATION.search(surname) or " " not in surname)):
        return None
    month = str(described.get("dateDeNaissance") or "")[:7]
    # Without a month a name alone would join strangers: then the person is
    # this company's only.
    apart = month if re.fullmatch(r"\d{4}-\d{2}", month) else f"siren {siren}"
    birth = name_case(family)
    used = name_case(_surname(described.get("nomUsage"))) or birth
    first = name_case(given)
    return Person(key=f"{surname}|{fold(given)}|{apart}",
                  name=f"{first} {used}".strip(), first_name=first, last_name=used,
                  birth_name=f"{first} {birth}".strip() if fold(used) != surname else None,
                  given=" ".join(fold(str(g or "")) for g in described.get("prenoms") or []),
                  month="" if apart.startswith("siren") else month)


def _one_person_a_name(officers: list[Officer]) -> list[Officer]:
    """One person entered twice in a record, once without a month of birth
    (254 companies of the first load) or with another month of the same year
    (123), is one. Only the same given names count, and never another year:
    in 75 companies father and son share a name."""
    known: dict[tuple[str, str], list[Person]] = {}
    for person in (o.person for o in officers if o.person and o.person.month):
        known.setdefault((person.key.rsplit("|", 1)[0], person.month[:4]), []).append(person)

    def key(person: Person) -> str:
        name = person.key.rsplit("|", 1)[0]
        if person.month:
            return min(p.key for p in known[(name, person.month[:4])] if p.given == person.given)
        others = {p.key for (n, _), people in known.items() if n == name for p in people}
        return others.pop() if len(others) == 1 else person.key

    return [replace(o, person=replace(o.person, key=key(o.person))) if o.person else o
            for o in officers]


def _siren(raw: Any) -> str | None:
    digits = re.sub(r"\D", "", str(raw or ""))[:9]
    return digits if len(digits) == 9 and int(digits) else None


def _roles(power: dict, commercial: bool) -> tuple[str, ...]:
    """The roles of one entry that we keep, "99" only where it can mean
    nothing but running the company."""
    said = (str(power.get(k) or "") for k in ("roleEntreprise", "secondRoleEntreprise"))
    return tuple(r for r in said if r in RUNS or r in PARTNERS or (r == "99" and commercial))


def _registered_name(company: dict) -> str | None:
    return " ".join(str(company.get("denomination") or "").split()) or None


def _officer(power: dict, siren: str, commercial: bool, ended: bool) -> Officer | None:
    """One entry of ``pouvoirs``; None where the role is not one we keep or
    the register does not say who holds it. Nobody is in office at a company
    struck off, whatever the entry still says.

    An officer company's own ``indicateurAssocieUnique`` is not read: it says
    that company has a single shareholder, not that it is this one's (it is
    set on auditors). The first load took it for a stake of 100% and stated
    7,765 that had to be taken back (2026-12-13)."""
    company = power.get("entreprise") or {}
    roles = _roles(power, commercial)
    if not roles:
        return None
    current = bool(power.get("actif")) and not ended
    if power.get("typeDePersonne") == "INDIVIDU":
        person = _person((power.get("individu") or {}).get("descriptionPersonne") or {}, siren)
        return Officer(roles, current, person=person) if person else None
    holder = _siren(company.get("siren"))
    if holder is None or holder == siren:
        return None
    return Officer(roles, current, siren=holder,
                   company_name=_registered_name(company))


def parse(raw: dict) -> Record:
    """A raw record as a Record."""
    formality = raw.get("formality") or {}
    content = formality.get("content") or {}
    siren = str(formality.get("siren") or raw.get("siren"))
    kind = next((k for k in (LEGAL_PERSON, SOLE_TRADER, FARM) if content.get(k)), None)
    if formality.get("diffusionINSEE") == "N":
        return Record(siren, kind, hidden=True)
    body = content.get(kind) or {} if kind else {}
    powers = ((body.get("composition") or {}).get("pouvoirs") or []) if kind == LEGAL_PERSON else []
    company = (body.get("identite") or {}).get("entreprise") or {}
    form = str(formality.get("formeJuridique") or company.get("formeJuridique") or "")
    facts = _facts(formality, body)
    ended = "struck_off_date" in facts
    return Record(
        siren=siren, kind=kind, hidden=False, updated_at=str(raw.get("updatedAt") or ""),
        facts=facts, first_created=_registered(formality, company),
        name=_registered_name(company) if kind == LEGAL_PERSON else None,
        officers=tuple(_one_person_a_name(
            [o for o in (_officer(p, siren, form.startswith(_COMMERCIAL), ended)
                         for p in powers) if o])))


def newest(raws: list[dict]) -> Record | None:
    """The record to believe where the register has several of one SIREN:
    hidden if any is, else the last updated."""
    records = [parse(raw) for raw in raws]
    if not records:
        return None
    return next((r for r in records if r.hidden), None) or max(records, key=lambda r: r.updated_at)
