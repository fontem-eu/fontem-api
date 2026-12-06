"""CPV divisions: the 45 top-level groups of the EU's Common Procurement
Vocabulary, named in the reader's language.

- ``GET /cpv/divisions?lang=`` — every division's two-digit code and name.

The names are the Publications Office's own, from the code list committed
with the CPV loader (src/etl/load_cpv.py, ``cpv_2008_core.gc.gz``) in all 24
EU languages. The home page's theme chips name what contracts buy with
them; nothing here is a label typed by hand.
"""
from __future__ import annotations

import functools
from typing import Annotated

from fastapi import APIRouter, Query, Response

from src.api.lang import safe_lang
from src.etl.load_cpv import GC_FILE, parse_genericode

router = APIRouter(prefix="/cpv", tags=["cpv"])

#: The code list changes once a year at most; a day is short enough.
_CACHE_CONTROL = "public, max-age=86400"


@functools.lru_cache(maxsize=1)
def divisions_by_lang() -> dict[str, list[dict[str, str]]]:
    """Each language's divisions, by code. Read once per process (about two
    seconds: the file holds every code in every language)."""
    names: dict[str, dict[str, str]] = {}
    for code, _parent, lang, label, _level in parse_genericode(GC_FILE):
        # A division is a code with only its first two digits set
        # ("45000000"); its two digits are how contracts are grouped by it.
        if len(code) >= 8 and code[2:8] == "000000":
            names.setdefault(lang, {})[code[:2]] = label
    return {lang: [{"code": c, "label": by_code[c]} for c in sorted(by_code)]
            for lang, by_code in names.items()}


@router.get("/divisions")
def cpv_divisions(
    response: Response,
    lang: Annotated[str | None, Query(max_length=16)] = None,
) -> dict:
    """The CPV divisions ("45": construction work), named in ``lang`` — an
    EU language; English for anything else."""
    table = divisions_by_lang()
    chosen = safe_lang(lang)
    if chosen not in table:
        chosen = "en"
    response.headers["Cache-Control"] = _CACHE_CONTROL
    return {"lang": chosen, "divisions": table[chosen]}
