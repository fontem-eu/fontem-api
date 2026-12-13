"""Reading DECP's values (France's essential procurement data): SIRENs,
amounts, dates, codes and the yes/no clauses.

DECP is typed in by 29,000 buyers and passes through some 70 platforms, so
each reader here knows the placeholders and units seen in the published file
(2026-12-11, 3.4M rows) and returns None for a value that says nothing.
"""

from __future__ import annotations

import datetime as dt
import html
import math
import re
import unicodedata
from typing import Any, Iterable

from src.etl.identifiers import canon_vat

_SPACE = re.compile(r"\s+")
_NOT_DIGIT = re.compile(r"\D")
#: La Poste's SIREN: its SIRETs do not pass the check digit (INSEE's rule).
_LA_POSTE = "356000000"

#: The INSEE department -> NUTS-3 (2021/2024 classification, the same for France).
DEPARTMENT_NUTS = {
    "01": "FRK21", "02": "FRE21", "03": "FRK11", "04": "FRL01", "05": "FRL02", "06": "FRL03",
    "07": "FRK22", "08": "FRF21", "09": "FRJ21", "10": "FRF22", "11": "FRJ11", "12": "FRJ22",
    "13": "FRL04", "14": "FRD11", "15": "FRK12", "16": "FRI31", "17": "FRI32", "18": "FRB01",
    "19": "FRI21", "2A": "FRM01", "2B": "FRM02", "21": "FRC11", "22": "FRH01", "23": "FRI22",
    "24": "FRI11", "25": "FRC21", "26": "FRK23", "27": "FRD21", "28": "FRB02", "29": "FRH02",
    "30": "FRJ12", "31": "FRJ23", "32": "FRJ24", "33": "FRI12", "34": "FRJ13", "35": "FRH03",
    "36": "FRB03", "37": "FRB04", "38": "FRK24", "39": "FRC22", "40": "FRI13", "41": "FRB05",
    "42": "FRK25", "43": "FRK13", "44": "FRG01", "45": "FRB06", "46": "FRJ25", "47": "FRI14",
    "48": "FRJ14", "49": "FRG02", "50": "FRD12", "51": "FRF23", "52": "FRF24", "53": "FRG03",
    "54": "FRF31", "55": "FRF32", "56": "FRH04", "57": "FRF33", "58": "FRC12", "59": "FRE11",
    "60": "FRE22", "61": "FRD13", "62": "FRE12", "63": "FRK14", "64": "FRI15", "65": "FRJ26",
    "66": "FRJ15", "67": "FRF11", "68": "FRF12", "69": "FRK26", "70": "FRC23", "71": "FRC13",
    "72": "FRG04", "73": "FRK27", "74": "FRK28", "75": "FR101", "76": "FRD22", "77": "FR102",
    "78": "FR103", "79": "FRI33", "80": "FRE23", "81": "FRJ27", "82": "FRJ28", "83": "FRL05",
    "84": "FRL06", "85": "FRG05", "86": "FRI34", "87": "FRI23", "88": "FRF34", "89": "FRC14",
    "90": "FRC24", "91": "FR104", "92": "FR105", "93": "FR106", "94": "FR107", "95": "FR108",
    "971": "FRY10", "972": "FRY20", "973": "FRY30", "974": "FRY40", "976": "FRY50",
}
#: The INSEE region -> NUTS-1 (the 2016 regions are the NUTS-1 ones).
REGION_NUTS = {
    "11": "FR1", "24": "FRB", "27": "FRC", "28": "FRD", "32": "FRE", "44": "FRF", "52": "FRG",
    "53": "FRH", "75": "FRI", "76": "FRJ", "84": "FRK", "93": "FRL", "94": "FRM",
    "01": "FRY1", "02": "FRY2", "03": "FRY3", "04": "FRY4", "06": "FRY5",
}

#: DECP's procedure names -> the eForms codes TED contracts carry. The
#: "procédure adaptée" (below the EU thresholds) has none.
_PROCEDURES = (
    ("sans publicite ni mise en concurrence", "neg-wo-call"),
    ("appel d offres ouvert", "open"),
    ("appel d offres restreint", "restricted"),
    ("dialogue competitif", "comp-dial"),
    ("partenariat d innovation", "innovation"),
    ("avec negociation", "neg-w-call"),
    ("avec mise en concurrence", "neg-w-call"),
)
#: Cells that say "nothing here" in the clause columns.
_NOTHING = re.compile(r"^(sans objet|pas de .*|aucun.*|neant|non renseigne|donnee non disponible)$")


def text(raw: Any) -> str | None:
    """One line of text, HTML entities decoded; None when empty."""
    s = _SPACE.sub(" ", html.unescape(str(raw if raw is not None else ""))).strip()
    return s or None


def fold(raw: Any) -> str:
    """Lower-case ASCII words: how two feeds' spellings of a title compare."""
    s = re.sub("[\u2018\u2019\u00b4`]", "'", html.unescape(str(raw or "")))
    s = unicodedata.normalize("NFKD", s)
    s = s.encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def siren_valid(siren: str) -> bool:
    """Nine digits that pass the Luhn check INSEE issues SIRENs with."""
    if not re.fullmatch(r"\d{9}", siren) or siren == "0" * 9:
        return False
    total = 0
    for i, digit in enumerate(reversed(siren)):
        n = int(digit) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0 or siren == _LA_POSTE


#: A SIREN with the activity code where the rest of the SIRET belongs
#: ("330471780" + "8121Z"), or typed before the whole SIRET. Of the 3,009 of
#: the first kind, 3,008 pass the check; by chance 300 would.
_SIREN_AND_MORE = re.compile(r"(\d{9})(?:\d{2,4}[A-Z][A-Z0-9]{0,2}|\1\d{5})")


def siren_of(raw: Any) -> str | None:
    """The SIREN in a SIRET, a SIREN or a French VAT number; None when the
    value holds none that passes its check."""
    compact = re.sub(r"[\s.\-/]", "", str(raw or "")).upper()
    if more := _SIREN_AND_MORE.fullmatch(compact):
        compact = more[1]
    if re.fullmatch(r"FR[A-Z0-9]{2}\d{9}", compact):
        compact = compact[4:]
    if not compact.isdigit():
        return None
    # A SIRET whose leading zero a spreadsheet dropped has 13 digits.
    if len(compact) == 13:
        compact = "0" + compact
    if len(compact) not in (9, 14):
        return None
    return compact[:9] if siren_valid(compact[:9]) else None


def foreign_vat(raw: Any) -> str | None:
    """A foreign holder's VAT number; None for anything else (DECP's
    'HORS-UE' ids are the platforms' own numbers, or '00001')."""
    vat = canon_vat(str(raw or ""))
    return vat if vat and not vat.startswith("FR") else None


_FILLER_NUMBER = re.compile(r"0*\d{1,2}|(\d)\1{5,}")


def unnamed_supplier(raw: Any) -> str | None:
    """Why an id names no company, as the rule id the contract page words.
    None for a blank, and for an id we merely can't read: it may be a
    person's tax number, which is never passed on."""
    if fold(raw) == "donnee protegee":
        return "fr.supplier_protected"
    if _FILLER_NUMBER.fullmatch(re.sub(r"\W", "", str(raw or ""))):
        return "fr.supplier_filler_number"
    return None


def day(raw: Any, latest: dt.date) -> str | None:
    """An ISO date between 2000 and ``latest``: 1,600 notifications are
    dated in the years 1 to 1024 or in the future."""
    if isinstance(raw, dt.datetime):
        raw = raw.date()
    if not isinstance(raw, dt.date):
        return None
    return raw.isoformat() if dt.date(2000, 1, 1) <= raw <= latest else None


def number(raw: Any) -> float | None:
    """A finite number (the share columns hold NaN)."""
    if raw is None or isinstance(raw, bool):
        return None
    value = float(raw)
    return value if math.isfinite(value) else None


def share(raw: Any) -> float | None:
    """A share of 0..1; one typed as a percentage is divided by 100, and
    anything else is not a share (713.93)."""
    value = number(raw)
    if value is None or value < 0 or value > 100:
        return None
    return round(value if value <= 1 else value / 100, 4)


def tenders(raw: Any, feeds: Iterable[str] = ()) -> int | None:
    """How many tenders were received: none, a negative count, 999 and
    beyond are placeholders (as for TED), and so is EDF's 99, on all 6,750
    contracts its feed publishes. Large counts elsewhere are real: everyone
    admitted to a dynamic purchasing system, on each contract under it."""
    value = number(raw)
    if value is None or not 1 <= value < 999 or (value == 99 and "edf" in feeds):
        return None
    return int(value)


def months(raw: Any) -> int | None:
    """A duration in months, up to 99 years."""
    value = number(raw)
    return int(value) if value is not None and 1 <= value <= 1188 else None


def is_placeholder(amount: float) -> bool:
    """An amount typed to fill the field, not a price: 99999999.99 and
    12311111111 (eight or more digits that repeat), or up to twelve times
    99,999,999 or more nines ("no maximum", over four years)."""
    whole = int(amount)
    digits = str(whole)
    if len(digits) < 8:
        return False
    if len(set(digits)) == 1 or (len(digits) >= 10 and digits[3] != "0"
                                 and len(set(digits[3:])) == 1):
        return True
    return any(whole % nines == 0 and whole // nines <= 12
               for nines in (10 ** n - 1 for n in range(8, len(digits) + 1)))


def clause(raw: Any) -> str | None:
    """A clause column's wording without its "nothing here" entries: "Pas de
    considération environnementale, Clause environnementale" -> "Clause
    environnementale"."""
    parts = [p.strip() for p in (text(raw) or "").split(",")]
    kept = [p for p in parts if p and not _NOTHING.match(fold(p))]
    return ", ".join(dict.fromkeys(kept)) or None


def has_clause(raw: Any) -> bool | None:
    """Whether a clause column names any: None when it was left empty."""
    if text(raw) is None:
        return None
    return clause(raw) is not None


def nature(raw: Any) -> str | None:
    """"MARCHE SUBSEQUENT" and "Marché subséquent" are one nature."""
    known = {"marche": "Marché", "accord cadre": "Accord-cadre",
             "marche subsequent": "Marché subséquent",
             "marche de partenariat": "Marché de partenariat",
             "marche de defense ou de securite": "Marché de défense ou de sécurité"}
    return known.get(fold(raw), text(raw))


def is_framework(nature_raw: Any, techniques_raw: Any) -> bool:
    """A framework agreement, by its nature (until 2023) or its technique."""
    return "accord cadre" in fold(nature_raw) or "accord cadre" in fold(techniques_raw)


def procedure_type(raw: Any) -> str | None:
    """The eForms code of a DECP procedure name."""
    folded = fold(raw)
    return next((code for words, code in _PROCEDURES if words in folded), None)


def department_of(code: Any) -> str | None:
    """The department of a postal or commune code, or a department code."""
    c = re.sub(r"\s", "", str(code or "")).upper()
    if re.fullmatch(r"\d", c):
        c = "0" + c
    if re.fullmatch(r"\d{4}", c):
        c = "0" + c                       # a postal code whose zero was dropped
    if c in DEPARTMENT_NUTS:
        return c
    if re.fullmatch(r"2[AB]\d{3}", c):
        return c[:2]
    if not re.fullmatch(r"\d{5}", c):
        return None
    if c.startswith("20"):                # Corsican postal codes
        return "2A" if c < "20200" else "2B"
    head = c[:3] if c.startswith("97") else c[:2]
    return head if head in DEPARTMENT_NUTS else None


def place_nuts(code: Any, kind: Any) -> str | None:
    """The NUTS code of DECP's place of performance: NUTS-3 from a postal,
    commune or department code, NUTS-1 from a region, FR for the country."""
    what = fold(kind)
    if "region" in what:
        return REGION_NUTS.get(_NOT_DIGIT.sub("", str(code or "")).zfill(2))
    if "pays" in what:
        return "FR" if fold(code) in ("fr", "fra", "france") else \
            DEPARTMENT_NUTS.get(department_of(code) or "")
    if "canton" in what or "non disponible" in what:
        return None
    return DEPARTMENT_NUTS.get(department_of(code) or "")
