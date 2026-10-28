"""Names for Comext's codes, from Eurostat's SDMX codelists.

Country and CN labels for load_eu_trade's :Country and :HsCode nodes. The
codelists carry history the graph does not want in a name: country notes
("incl. ... -> 2000") and every CN vintage of a code, each closed by its
years.
"""

from __future__ import annotations

import re
from xml.etree import ElementTree

import httpx

from src.etl._http_retry import get_with_retry

CODELIST_URL = ("https://ec.europa.eu/eurostat/api/comext/dissemination/"
                "sdmx/2.1/codelist/ESTAT/{codelist}")

_VINTAGE = re.compile(r"\s*\((\d{4})-(\d{4})\)\s*$")
_SDMX_S = "{http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure}"
_SDMX_C = "{http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common}"
_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"


def parse_codelist(xml: bytes) -> dict[str, str]:
    """An SDMX 2.1 codelist → ``{code: English name}``."""
    out: dict[str, str] = {}
    for code in ElementTree.fromstring(xml).iter(f"{_SDMX_S}Code"):
        for name in code.iter(f"{_SDMX_C}Name"):
            if name.get(_XML_LANG) == "en" and name.text:
                out[code.get("id")] = name.text.strip()
                break
    return out


def clean_country_label(label: str) -> str:
    """Drop Eurostat's history notes: "United States (incl. Navassa
    Island (part of 'UM') from 1995 -> 2000)" → "United States". A
    parenthesis without an arrow is part of the name and stays."""
    out, depth, start, keep_from = [], 0, 0, 0
    for i, ch in enumerate(label):
        if ch == "(":
            if depth == 0:
                start = i
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
            if depth == 0 and "->" in label[start:i]:
                out.append(label[keep_from:start])
                keep_from = i + 1
    out.append(label[keep_from:])
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _cn_text(part: str) -> str:
    text = _VINTAGE.sub("", part).strip()
    if text.isupper():
        text = text[0] + text[1:].lower()
    return text


def current_cn_label(label: str) -> str:
    """CN descriptions carry every vintage, each closed by its years:
    "... (2002-2500);... (1988-2001)". Keep the newest; sentence-case the
    all-capitals chapter titles.

    A heading number reused after a gap names its old meaning too: 8524 is
    flat panel display modules from 2022 and was records and tapes until
    2006, and the flows of those years carry the same code (also 8485 and
    8508)."""
    parts = re.split(r"(?<=\(\d{4}-\d{4}\));", label)
    dated = sorted(((int(m.group(1)), int(m.group(2)), part) for part in parts
                    if (m := _VINTAGE.search(part))), key=lambda d: d[1])
    if not dated:
        return _cn_text(parts[0])
    start, _, newest = dated[-1]
    text = _cn_text(newest)
    if len(dated) > 1 and dated[-2][1] < start - 1:
        _, end, older = dated[-2]
        if _cn_text(older) != text:
            text += f" (from {start}; until {end}: {_cn_text(older)})"
    return text


def fetch_codelist(codelist: str) -> dict[str, str]:
    resp = get_with_retry(CODELIST_URL.format(codelist=codelist),
                          timeout=httpx.Timeout(30.0, read=180.0))
    resp.raise_for_status()
    return parse_codelist(resp.content)
