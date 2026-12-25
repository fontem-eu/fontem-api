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
asks here last. But the documents outrank the index (2026-12-25): DILA gave
Atland's units of 2019-2026 the LEI of its subsidiary SCI Foncière Atland
Stains, Ipsen SA's that of Ipsen Pharma, Eutelsat Communications' that of
Eutelsat S.A.; a regional Crédit Agricole's ISIN listed Crédit du Nord's.
An LEI or ISIN gives way to the company the documents name (``Documents``)
when its own company has a register number and they never print it:

- an ISIN, for the units of the issuer whose documents name another;
- an LEI, for every unit that gives it or takes it as its issuer's only LEI,
  when the issuers that give it name the same other company and none of
  their documents print its own company's numbers.
"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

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
#: A number fewer of an issuer's documents print does not outrank the LEI or
#: ISIN its index gives: PARFUMS JACQUES BOGART's one prints another Bogart
#: company's SIREN on page 31.
OVERRULE_FILES = 3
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

#: The LEIs DILA's units give, and which issuers give each.
_GIVEN = """
SELECT lei, array_agg(DISTINCT issuer) FROM infofin.unit
WHERE lei IS NOT NULL AND issuer IS NOT NULL GROUP BY lei
"""

#: The company of each LEI, with the numbers to look for in its documents.
COMPANIES_BY_LEI = """
UNWIND $leis AS lei
MATCH (c:Company {lei: lei})
RETURN lei, c.gmr_id AS gmr_id, c.registered_as AS registered_as, c.country AS country,
       c.lei AS company_lei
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
    """The company an issuer's documents name, by which number, in how many."""

    gmr_id: str
    number: str
    files: int = 0


#: (kind, value) of a number as compared: spaces, dots and leading zeros
#: aside, whatever its country (the graph holds CACIB's SIREN under the
#: country of its London branch; AKKA prints its Belgian number with dots).
Compared = tuple[str, str]


def compared(kind: str, value: str) -> Compared:
    """A number as compared with another."""
    return kind, value.replace(" ", "").replace(".", "").lstrip("0")


@dataclass(frozen=True)
class Held:
    """A company the graph holds, and the numbers its documents would print."""

    gmr_id: str
    numbers: frozenset[Compared] = frozenset()


def company_of(row) -> Held:
    """A company of a look-up's row (COMPANIES_BY_LEI, graph.COMPANIES_BY_ISIN)."""
    numbers = set()
    if row["company_lei"]:
        numbers.add(compared("lei", row["company_lei"]))
    if row["registered_as"]:
        numbers.add(compared("register", row["registered_as"]))
    return Held(row["gmr_id"], frozenset(numbers))


@dataclass(frozen=True)
class Documents:
    """What the issuers' documents print, the company they name, and the
    LEIs they overrule (``documents``)."""

    named: dict[str, Named] = field(default_factory=dict)
    printed: dict[str, frozenset[Compared]] = field(default_factory=dict)
    overruled: dict[str, Named] = field(default_factory=dict)

    def prints(self, issuer: str, company: Held) -> bool:
        """Whether any of an issuer's documents prints a number of the company."""
        return bool(company.numbers & self.printed.get(issuer, frozenset()))

    def overrule(self, issuer: str | None, company: Held) -> Named | None:
        """The company an issuer's documents name in place of this one: another,
        in OVERRULE_FILES of them at least, while they never print this one's
        numbers, and it has a register number."""
        found = self.named.get(issuer) if issuer else None
        if found is None or found.gmr_id == company.gmr_id or found.files < OVERRULE_FILES:
            return None
        if not any(kind == "register" for kind, _ in company.numbers):
            return None
        return None if self.prints(issuer, company) else found

    def overruled_leis(self, given: dict[str, list[str]],
                       companies: dict[str, Held]) -> dict[str, Named]:
        """{lei: company} for the LEIs whose issuers' documents name one same
        other company, none of them printing the LEI's own company's numbers."""
        out = {}
        for lei, who in given.items():
            company = companies.get(lei)
            if company is None or any(self.prints(issuer, company) for issuer in who):
                continue
            votes = {}
            for issuer in who:
                instead = self.overrule(issuer, company)
                if instead:
                    votes[instead.gmr_id] = instead
            if len(votes) == 1:
                out[lei] = next(iter(votes.values()))
        return out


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
    return Named(best, fit[2], fit[1])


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
    return _named(_printed(conn), dict(conn.execute(_READ).fetchall()), session)


def companies_by_lei(session, leis: list[str]) -> dict[str, Held]:
    """{lei: its company} for the LEIs the graph holds."""
    out = {}
    for i in range(0, len(leis), _ASKED):
        for row in session.run(COMPANIES_BY_LEI, leis=leis[i:i + _ASKED]):
            out[row["lei"]] = company_of(row)
    return out


def documents(conn: psycopg.Connection, session) -> Documents:
    """What every issuer's documents print and name, and the LEIs they overrule."""
    printed = _printed(conn)
    found = Documents(_named(printed, dict(conn.execute(_READ).fetchall()), session),
                      {issuer: frozenset(compared(kind, value) for kind, _, value in numbers)
                       for issuer, numbers in printed.items()})
    given = dict(conn.execute(_GIVEN).fetchall())
    overruled = found.overruled_leis(given, companies_by_lei(session, sorted(given)))
    return Documents(found.named, found.printed, overruled)


def _named(printed: dict[str, dict[Number, Printed]], read: dict[str, int],
           session) -> dict[str, Named]:
    printers: dict[Number, set[str]] = defaultdict(set)
    for issuer, numbers in printed.items():
        for number in numbers:
            printers[number].add(core(issuer))
    companies = _companies(session, {n for n, who in printers.items() if len(who) <= MANY})
    found = {issuer: _choice(issuer, numbers, read.get(issuer, 0), companies)
             for issuer, numbers in printed.items()}
    return {issuer: choice for issuer, choice in found.items() if choice}
