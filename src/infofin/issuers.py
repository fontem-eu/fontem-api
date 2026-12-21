"""Whose number is it: the company an issuer's own documents name.

Most units DILA indexes before 2019 give no LEI, but their PDFs print official
numbers (reading.py). A document also prints other companies' numbers, so an
issuer is taken for the company of a number only when (owner, 2026-12-21):

- **the names are alike**: DILA's name of the issuer and a current or former
  name of the company, legal forms aside. This leaves out its auditor, its
  bank and its subsidiaries of another name;
- **few issuers print it** (MANY): a number many print is an auditor's or a
  listing sponsor's, whatever its name;
- **it stands where an issuer's number stands**: near the front of a document,
  or in many of them. MORGAN STANLEY prints MORGAN STANLEY B.V.'s number too,
  on page 71 of four documents in a hundred. Only a company that bears the
  issuer's name as written needs none of this;
- **no other company fits as well**: the best name wins, then the number in
  most documents; two that come close are left alone. A name that only holds
  the other, or is held by it, counts for the number most of the documents
  print and no other: a subsidiary prints its parent's number too.

Scored on the first full read (521,000 PDFs, 2026-12-21): of 1,080 issuers whose
company was known by LEI or ISIN it names the same one for 1,067, and most of
the 13 others have a wrong ISIN link. The list of links it added was read through
by hand.

It says nothing of a unit that gives its own LEI or a listed ISIN: graph.py
asks here last.
"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

import psycopg
from rapidfuzz import fuzz

from src.etl.decp_fr_values import fold

#: Names at least this alike are one name spelled twice.
ALIKE = 0.8
#: A name that holds the other whole ("MICHELIN", "Compagnie Générale des
#: Établissements Michelin"): below an identical name, so TOTAL CAPITAL's own
#: number beats its parent TOTAL's.
CONTAINED = 0.85
#: ... and it takes this many documents: PERCEVA HOLDING's one prints PERCEVA's.
CONTAINED_FILES = 3
#: A number more issuers than this print is not an issuer's.
MANY = 8
#: An issuer's own number is on one of a document's first pages, or in this
#: share of its documents.
FRONT = 10
OFTEN = 0.1
#: Two companies whose names fit alike: the number of one must be in this many
#: times the documents of the other's.
CLEAR = 5
#: Names (core) DILA gives to the filings of several companies: HSBC Holdings
#: and HSBC France; the Crédit Mutuel's federal bank, alliance and caisses.
SEVERAL = frozenset({"hsbc", "credit mutuel"})
#: Countries whose register numbers repeat: each German court counts from 1.
REPEATED = frozenset({"DEU"})
_ASKED = 2000

_FORMS = re.compile(
    r"\b(?:societe anonyme|societe europeenne|public limited company|aktiengesellschaft"
    r"|naamloze vennootschap|s a s u|s a s|s a r l|s c a|s p a|p l c|s a|s e|n v|b v|a g"
    r"|sasu|sas|sarl|sca|spa|sa|se|nv|bv|plc|ag|gmbh|ltd|limited|inc|corp|corporation)\b")

#: Every issuer's printed numbers, in how many of its documents, how near the front.
_PRINTED = """
SELECT u.issuer, n.kind, n.country, n.value, count(DISTINCT n.file), min(n.page)
FROM infofin.doc_number n JOIN infofin.unit u ON u.file = n.file
WHERE u.issuer IS NOT NULL
  AND (n.kind = 'lei' OR (n.kind = 'register' AND n.country <> ''))
GROUP BY u.issuer, n.kind, n.country, n.value
"""
#: How many of its documents could be read.
_READ = """
SELECT u.issuer, count(DISTINCT r.file)
FROM infofin.doc_read r JOIN infofin.unit u ON u.file = r.file
WHERE u.issuer IS NOT NULL AND r.status = 'read' GROUP BY u.issuer
"""

BY_LEI = """
UNWIND $values AS value MATCH (c:Company {lei: value})
RETURN value, c.gmr_id AS gmr_id, c.name AS name, c.aliases AS aliases, c.lei AS lei
"""
BY_REGISTER = """
UNWIND $values AS value MATCH (c:Company {registered_as: value, country: $country})
RETURN value, c.gmr_id AS gmr_id, c.name AS name, c.aliases AS aliases, c.lei AS lei
"""

#: (kind, country, value)
Number = tuple[str, str, str]


@dataclass(frozen=True)
class Company:
    """The company a number names, under its records' names and its former ones."""

    gmr_id: str
    current: tuple[str, ...]
    former: tuple[str, ...] = ()


@dataclass(frozen=True)
class Printed:
    """A number in an issuer's documents: in how many, on what page at the earliest."""

    files: int
    page: int


@dataclass(frozen=True)
class Named:
    """The company an issuer's documents name, by which number."""

    gmr_id: str
    number: str


def core(name: str) -> str:
    """A name's words without its legal form ("L'AIR LIQUIDE S.A." -> "l air liquide")."""
    folded = fold(name)
    return " ".join(_FORMS.sub(" ", folded).split()) or folded


def alike(one: str, other: str) -> float:
    """How alike two names are, 0 to 1. A name inside the other is CONTAINED
    when they share a word of four letters or more ("PEUGEOT" in "PSA PEUGEOT
    CITROEN", never "BNP" alone)."""
    a, b = core(one), core(other)
    if not a or not b:
        return 0.0
    if a.replace(" ", "") == b.replace(" ", ""):
        return 1.0
    score = fuzz.token_sort_ratio(a, b) / 100
    ours, theirs = set(a.split()), set(b.split())
    held = ours <= theirs or theirs <= ours
    if score < CONTAINED and held and any(len(word) >= 4 for word in ours & theirs):
        return CONTAINED
    return score


def _letters(name: str) -> str:
    return fold(name).replace(" ", "")


def _fit(issuer: str, company: Company, seen: Printed, most: int, read: int) -> float:
    """How well a company fits an issuer that prints its number so: 0 for not at all."""
    if any(_letters(issuer) == _letters(name) for name in company.current):
        return 1.0
    score = max((alike(issuer, n) for n in company.current + company.former), default=0.0)
    if score < ALIKE or not (seen.page <= FRONT or seen.files >= OFTEN * read):
        return 0.0
    if score == CONTAINED and (seen.files < most or seen.files < CONTAINED_FILES):
        return 0.0
    return score


def _one_number(country: str, value: str) -> str:
    """A number as one spelling: British and Irish ones are printed with and
    without their leading zeros."""
    return value.lstrip("0") if country in ("GBR", "IRL") else value


def _spellings(country: str, value: str) -> set[str]:
    """A register number as GLEIF and the national registers write it."""
    spelled = {value}
    if country == "FRA":
        spelled.add(f"{value[:3]} {value[3:6]} {value[6:]}")
    elif country == "BEL":
        spelled.add(value.replace(".", ""))
    elif country in ("GBR", "IRL"):
        spelled |= {value.zfill(7), value.zfill(8)}
    return spelled


def _company(records: list) -> Company:
    """One company of its several records: the one with an LEI, all their names."""
    best = min(records, key=lambda r: (r["lei"] is None, r["gmr_id"]))
    return Company(best["gmr_id"], tuple(sorted({r["name"] for r in records if r["name"]})),
                   tuple(sorted({n for r in records for n in r["aliases"] or () if n})))


def _ask(session, cypher: str, spelled: dict[str, str], **params) -> dict[str, list[Company]]:
    """{number: its companies}: one, but where a country's numbers repeat."""
    rows = defaultdict(list)
    asked = sorted(spelled)
    for i in range(0, len(asked), _ASKED):
        for r in session.run(cypher, values=asked[i:i + _ASKED], **params):
            rows[spelled[r["value"]]].append(r)
    apart = params.get("country") in REPEATED
    return {value: [_company([r]) for r in found] if apart else [_company(found)]
            for value, found in rows.items()}


def _companies(session, numbers: Iterable[Number]) -> dict[Number, list[Company]]:
    """{number: its companies} for the numbers the graph holds."""
    asked: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
    for kind, country, value in numbers:
        for spelling in _spellings(country, value):
            asked[(kind, country)][spelling] = value
    out = {}
    for (kind, country), spelled in asked.items():
        found = (_ask(session, BY_LEI, spelled) if kind == "lei"
                 else _ask(session, BY_REGISTER, spelled, country=country))
        out.update({(kind, country, value): these for value, these in found.items()})
    return out


def _choice(issuer: str, printed: dict[Number, Printed], read: int,
            companies: dict[Number, list[Company]]) -> Named | None:
    """The one company whose name fits best, by the number most documents print."""
    if core(issuer) in SEVERAL:
        return None
    fits: dict[str, tuple[float, int, str]] = {}
    most = max(seen.files for seen in printed.values())
    for number, seen in printed.items():
        for company in companies.get(number, ()):
            if score := _fit(issuer, company, seen, most, read):
                fit = score, seen.files, " ".join(filter(None, number[1:]))
                fits[company.gmr_id] = max(fits.get(company.gmr_id, fit), fit)
    if not fits:
        return None
    best = max(fits, key=lambda gmr_id: (fits[gmr_id], gmr_id))
    fit = fits.pop(best)
    if any(other[0] == fit[0] and other[1] * CLEAR > fit[1] for other in fits.values()):
        return None
    return Named(best, fit[2])


def _printed(conn: psycopg.Connection) -> dict[str, dict[Number, Printed]]:
    """{issuer: {number: where its documents print it}}"""
    out: dict[str, dict[Number, Printed]] = defaultdict(dict)
    for issuer, kind, country, value, files, page in conn.execute(_PRINTED):
        number = kind, country, _one_number(country, value)
        seen = out[issuer].get(number, Printed(0, page))
        out[issuer][number] = Printed(seen.files + files, min(seen.page, page))
    return out


def named(conn: psycopg.Connection, session) -> dict[str, Named]:
    """{issuer: company} for the issuers whose documents name theirs."""
    printed = _printed(conn)
    read = dict(conn.execute(_READ).fetchall())
    printers: dict[Number, set[str]] = defaultdict(set)
    for issuer, numbers in printed.items():
        for number in numbers:
            printers[number].add(core(issuer))
    companies = _companies(session, {n for n, who in printers.items() if len(who) <= MANY})
    found = {issuer: _choice(issuer, numbers, read.get(issuer, 0), companies)
             for issuer, numbers in printed.items()}
    return {issuer: choice for issuer, choice in found.items() if choice}
