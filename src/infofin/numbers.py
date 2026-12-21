"""The official numbers a text prints: LEI, ISIN and company register numbers.

A listed company signs its releases with its register number ("RCS Paris
542 107 651"), and its reports name its LEI and its ISIN. Read from the text
of a document (reading.py), they say who filed it when the index does not.

Every number is checked before it is kept, by its check digit where its
register has one (LEI, ISIN, SIREN, French VAT, Belgian and Swiss numbers),
and a register number needs the words that announce one beside it ("RCS",
"registered number"): nine digits alone may be a share capital. A number is
written the way GLEIF writes it in ``Company.registered_as``.

A document may also print someone else's number: its auditor's, its bank's, a
subsidiary's. This module says what is printed, not whose it is.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

import pycountry

from src.data_quality.company_identity import official_numbers

LEI, ISIN, REGISTER = "lei", "isin", "register"


@dataclass(frozen=True)
class Number:
    """A number as printed: its kind, the country of its register (ISO alpha-3,
    "" where the text does not say; "" for an LEI or an ISIN), and what
    announced it."""

    kind: str
    country: str
    value: str
    cue: str


_ISIN_PREFIXES = {c.alpha_2 for c in pycountry.countries} | {"XS", "EU"}

_RCS = r"R ?\.? ?C ?\.? ?S\b\.?"
#: Nine digits or more, each at most one space or point from the next.
_DIGITS = r"\d(?:[ .]?\d)"

_LEI = re.compile(r"(?<![A-Z0-9])[A-Z0-9]{18}\d{2}(?![A-Z0-9])")
_ISIN = re.compile(r"(?<![A-Z0-9])[A-Z]{2}[A-Z0-9]{9}\d(?![A-Z0-9])")
_FR_AFTER = re.compile(rf"(?<!\d)({_DIGITS}{{8,22}}) ?[-\u2013,;:(]{{0,2}} ?{_RCS}", re.I)
_FR_BEFORE = re.compile(
    rf"(?P<cue>{_RCS}|SIREN\b|SIRET\b|registre du commerce|register of commerce"
    r"|commercial regist\w+|trade (?:and companies )?regist\w+|companies regist\w+|immatricul\w+)"
    rf"[^\d]{{0,70}}?(?P<number>{_DIGITS}{{8,13}})(?![ .]?\d)", re.I)
_FR_VAT = re.compile(r"\bFR ?(\d{2}) ?(\d{3}[ .]?\d{3}[ .]?\d{3})(?!\d)")
_LUX = re.compile(rf"(?:{_RCS}|regist\w+)[^\d]{{0,60}}?Luxembourg[^\d]{{0,50}}?"
                  r"\bB ?\.?(\d{1,3}[ .]\d{3}|\d{2,6})(?!\d)", re.I)
_BEL = re.compile(r"(?:\b(?:RPM|RPR|BCE|KBO|TVA|BTW|VAT|BE)\b|entreprises?\b|ondernemingsnummer"
                  r"|enterprise number)[^\d]{0,30}?([01]\d{3}[ .]?\d{3}[ .]?\d{3})(?!\d)", re.I)
_CHE = re.compile(r"\bCHE ?-? ?(\d{3})\.(\d{3})\.(\d{3})(?!\d)")
_NLD = re.compile(r"(?:Chamber of Commerce|Kamer van Koophandel|\bKvK\b|trade register"
                  r"|handelsregister)[^\d]{0,70}?(\d{8})(?!\d)", re.I)
_DEU = re.compile(r"\bHR ?B\b[^\d]{0,12}?(\d{2,3} \d{3}|\d{2,6})(?!\d)")
_ENGLISH = re.compile(r"\b((?:registered|registration|company|incorporated)\b[^\d.;]{0,80}?"
                      r"\b(?:number|no\b\.?|n\u00b0)[ :)(]{0,3})"
                      r"((?:SC|NI|OC)?\d{4,8})(?![\d.,/])", re.I)
_NOT_ENGLISH = re.compile(rf"commerce|trade regist|commercial regist|handelsregister|{_RCS}", re.I)
_PLACES = (("jersey", "JEY"), ("guernsey", "GGY"), ("isle of man", "IMN"), ("ireland", "IRL"),
           ("england", "GBR"), ("wales", "GBR"), ("scotland", "GBR"), ("united kingdom", "GBR"))


def _base36(text: str) -> str:
    return "".join(str(int(ch, 36)) for ch in text)


def valid_lei(text: str) -> bool:
    """ISO 17442: twenty characters, 1 modulo 97. A run of digits only is not
    one (it passes one time in 97)."""
    return any(ch.isalpha() for ch in text) and int(_base36(text)) % 97 == 1


def valid_isin(text: str) -> bool:
    """ISO 6166: a country's prefix and a Luhn check digit over the digits."""
    if text[:2] not in _ISIN_PREFIXES:
        return False
    total = 0
    for i, digit in enumerate(reversed(_base36(text))):
        n = int(digit) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _valid_che(digits: str) -> bool:
    check = 11 - sum(int(d) * w for d, w in zip(digits, (5, 4, 3, 2, 7, 6, 5, 4))) % 11
    return check % 11 == int(digits[8]) and check != 10


def _bare(text: str) -> str:
    return re.sub(r"\D", "", text)


def _siren(digits: str) -> str | None:
    """The SIREN, its check digit right; None for any other nine digits."""
    if not int(digits):
        return None
    return digits if official_numbers("FRA", None, digits) else None


def _french(text: str) -> Iterator[Number]:
    for match in _FR_AFTER.finditer(text):  # "... 419 711 833 RCS Paris": the last nine
        if siren := _siren(_bare(match.group(1))[-9:]):
            yield Number(REGISTER, "FRA", siren, "rcs")
    for match in _FR_BEFORE.finditer(text):  # a SIRET is a SIREN and five digits
        if siren := _siren(_bare(match.group("number"))[:9]):
            cue = match.group("cue").lower()
            yield Number(REGISTER, "FRA", siren, cue if cue in ("siren", "siret") else "rcs")
    for match in _FR_VAT.finditer(text):
        siren = _siren(_bare(match.group(2)))
        if siren and (12 + 3 * (int(siren) % 97)) % 97 == int(match.group(1)):
            yield Number(REGISTER, "FRA", siren, "vat")


def _neighbours(text: str) -> Iterator[Number]:
    for match in _LUX.finditer(text):
        yield Number(REGISTER, "LUX", "B" + _bare(match.group(1)), "rcs")
    for match in _BEL.finditer(text):
        digits = _bare(match.group(1))
        if official_numbers("BEL", None, digits):
            yield Number(REGISTER, "BEL", f"{digits[:4]}.{digits[4:7]}.{digits[7:]}", "register")
    for match in _CHE.finditer(text):
        if _valid_che("".join(match.groups())):
            yield Number(REGISTER, "CHE", "CHE-" + ".".join(match.groups()), "register")
    for match in _NLD.finditer(text):
        yield Number(REGISTER, "NLD", match.group(1), "register")
    for match in _DEU.finditer(text):
        yield Number(REGISTER, "DEU", "HRB " + _bare(match.group(1)), "register")


def _english(text: str) -> Iterator[Number]:
    """"Registered in Jersey (number 127061)", "registered number 95996"."""
    for match in _ENGLISH.finditer(text):
        said = match.group(1).lower()
        if not _NOT_ENGLISH.search(said):
            country = next((iso3 for name, iso3 in _PLACES if name in said), "")
            yield Number(REGISTER, country, match.group(2).upper(), "register")


def numbers_in(text: str) -> Iterator[Number]:
    """Every checked number of a text, as often as it is printed."""
    text = re.sub(r"\s+", " ", text.replace("\u00ad", "").replace("\ufffe", ""))
    for found in _LEI.findall(text):
        if valid_lei(found):
            yield Number(LEI, "", found, "lei")
    for found in _ISIN.findall(text):
        if valid_isin(found):
            yield Number(ISIN, "", found, "isin")
    yield from _french(text)
    yield from _neighbours(text)
    yield from _english(text)


#: The surer announcement first, for a number printed under several.
_SURER = ("lei", "isin", "rcs", "siren", "siret", "vat", "register")


def tally(pages: Iterable[tuple[int, str]]) -> list[tuple[Number, int, int]]:
    """(number, times printed, first page) of a document's (page, text)s."""
    seen: dict[tuple[str, str, str], tuple[Number, int, int]] = {}
    for page, text in pages:
        for number in numbers_in(text):
            key = (number.kind, number.country, number.value)
            held, times, first = seen.get(key, (number, 0, page))
            seen[key] = (min(held, number, key=lambda n: _SURER.index(n.cue)), times + 1, first)
    return list(seen.values())
