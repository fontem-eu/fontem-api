"""GLEIF's code lists, as a file company pages read to name what a code means.

GLEIF's records say a company's legal form and register by code: legal form
``OV32`` (ISO 20275, the Entity Legal Forms list) is an Italian *società a
responsabilità limitata*, register ``RA000407`` (GLEIF's Registration Authorities
list) is Italy's Registro delle Imprese. Both lists are published by GLEIF
under CC0, and read here once into ``src/data/gleif_codes.json.gz``, committed like
the other reference files. A new release is a new URL below and a rerun:

    python -m src.etl.build_gleif_codes
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import logging
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

BASE = "https://www.gleif.org/lei-data/code-lists/"
#: ISO 20275 Entity Legal Forms, v1.6 (2026-02-19).
ELF_URL = (f"{BASE}iso-20275-entity-legal-forms-code-list/"
           "2026-02-19-elf-code-list-v1.6.csv")
#: GLEIF Registration Authorities list, v1.9 (2026-09-30).
RA_URL = f"{BASE}gleif-registration-authorities-list/2026-09-30_ra-list-v1.9.csv"
OUT = Path(__file__).resolve().parent.parent / "data" / "gleif_codes.json.gz"
_KEEPER = "organisation responsible for the Register"


def _rows(text: str) -> list[dict[str, str]]:
    return [{k.strip(): (v or "").strip() for k, v in row.items()}
            for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff")))]


def legal_forms(text: str) -> dict[str, dict]:
    """{code: {country, region, status, names: [[lang, name]], abbr: [...]}}: one entry a
    code, its names in each language the list gives (local first, then transliterated)."""
    out: dict[str, dict] = {}
    for row in _rows(text):
        code = row.get("ELF Code")
        if not code:
            continue
        entry = out.setdefault(code, {
            "country": row.get("Country Code (ISO 3166-1)") or None,
            "region": row.get("Country sub-division code (ISO 3166-2)") or None,
            "status": row.get("ELF Status ACTV/INAC") or None,
            "names": [], "abbr": []})
        lang = (row.get("Language Code (ISO 639-1)") or "").lower() or None
        for name in (row.get("Entity Legal Form name Local name"),
                     row.get("Entity Legal Form name Transliterated name (per ISO 01-140-10)")):
            if name and [lang, name] not in entry["names"]:
                entry["names"].append([lang, name])
        for abbr in (row.get("Abbreviations Local language") or "").split(";"):
            if abbr.strip() and abbr.strip() not in entry["abbr"]:
                entry["abbr"].append(abbr.strip())
    return out


def registers(text: str) -> dict[str, dict]:
    """{code: {name, local_name, organisation, local_organisation, country, jurisdiction,
    website}}: a register the list repeats for territories (France's Sirene, twelve rows)
    as its first row, the country's."""
    out: dict[str, dict] = {}
    for row in _rows(text):
        code = row.get("Registration Authority Code")
        if not code or code in out:
            continue
        out[code] = {k: v or None for k, v in {
            "name": row.get("International name of Register"),
            "local_name": row.get("Local name of Register"),
            "organisation": row.get(f"International name of {_KEEPER}"),
            "local_organisation": row.get(f"Local name of {_KEEPER}"),
            "country": row.get("Country Code"),
            "jurisdiction": row.get("Jurisdiction (country or region)"),
            "website": row.get("Website"),
        }.items()}
    return out


def build(client: httpx.Client) -> dict:
    """Both lists, read from GLEIF."""
    elf = client.get(ELF_URL)
    elf.raise_for_status()
    ra = client.get(RA_URL)
    ra.raise_for_status()
    return {"sources": {"elf": ELF_URL, "ra": RA_URL},
            "elf": legal_forms(elf.content.decode("utf-8")),
            "ra": registers(ra.content.decode("utf-8"))}


def main(argv: list[str] | None = None) -> None:
    """Read both lists and write the file."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with httpx.Client(timeout=60, follow_redirects=True,
                      headers={"User-Agent": "fontem-refdata/1.0"}) as client:
        data = build(client)
    args.out.write_bytes(gzip.compress(
        json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(),
        mtime=0))
    logger.info("wrote %s: %d legal forms, %d registers", args.out, len(data["elf"]),
                len(data["ra"]))


if __name__ == "__main__":
    main()
