"""What GLEIF's codes stand for: legal forms (ISO 20275) and registers.

Read from ``src/data/gleif_codes.json.gz`` (src/etl/build_gleif_codes.py writes it
from GLEIF's published lists, CC0), once, on first use.
"""
from __future__ import annotations

import functools
import gzip
import json
from pathlib import Path
from typing import Any

FILE = Path(__file__).resolve().parent / "gleif_codes.json.gz"
#: GLEIF's codes for "no code fits": the legal form, and the register.
NO_LEGAL_FORM = "8888"
NO_REGISTER = ("RA999999", "RA888888", "RA777777")


@functools.lru_cache(maxsize=1)
def _codes() -> dict[str, Any]:
    try:
        return json.loads(gzip.decompress(FILE.read_bytes()))
    except (OSError, ValueError):
        return {"elf": {}, "ra": {}}


def legal_form(value: str | None, lang: str | None = None) -> dict[str, Any] | None:
    """A legal form as a record states it: a code GLEIF's list names, in the reader's
    language if the list has it (else the first it gives); any other value as text."""
    if not value:
        return None
    entry = _codes()["elf"].get(value)
    if value == NO_LEGAL_FORM or (entry is not None and not entry["names"]):
        return {"code": value, "name": None, "abbr": None, "country": None}
    if entry is None:
        return {"code": None, "name": value, "abbr": None, "country": None}
    names = entry["names"]
    name = next((n for lg, n in names if lg and lang and lg == lang.lower()), names[0][1])
    return {"code": value, "name": name, "abbr": (entry["abbr"] or [None])[0],
            "country": entry["country"]}


def register(code: str | None) -> dict[str, Any] | None:
    """A register by its GLEIF code: its names, who keeps it, its website."""
    if not code or code in NO_REGISTER:
        return None
    entry = _codes()["ra"].get(code)
    if entry is None:
        return {"code": code, "name": None}
    return {"code": code, **entry}
