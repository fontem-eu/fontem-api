"""France's regulated information onto the graph: one :Disclosure per unit.

Each information unit becomes a Disclosure of system ``fr-info-financiere``,
keyed ``<agent>/<uin>``, with every field the index holds (the issuer as
DILA names it, LEI, ISIN, ticker, document types with their French and
English labels, status, the unit it corrects, the distribution list, the
dates it reached the AMF and the market, the file) and ``FILED_BY`` the
company: the one carrying the unit's LEI, else the one listed under its
ISIN, else the one carrying the only LEI its issuer gives on its other units
(``detail_issuer_lei_inferred``). DILA's units carry LEIs from February
2019 only; an issuer's older units name it the same way and give none. An
issuer DILA names with two LEIs gets none. Last, the company whose number its
documents print, when the names are alike (issuers.py;
``detail_issuer_number_printed``). The documents also outrank an LEI or
ISIN whose company they never print while they name another (issuers.py;
``detail_issuer_overruled``: ``lei`` or ``isin``). A unit whose issuer the
graph does not hold stays without the edge; ``infofin.emitted`` remembers what
was emitted, so only a unit that changed is emitted again (``again``: every
unit is checked, after a change of rule).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from fontem_event_schemas import builders

from src.infofin import issuers
from src.infofin.index import COLUMNS, FILES, real_date
from src.infofin.issuers import Documents, Held

SYSTEM = "fr-info-financiere"
IRI = "http://data.fontem.eu/id/Disclosure/fr-info-financiere/{}"

EMITTED_SQL = """
CREATE TABLE IF NOT EXISTS infofin.emitted (
    agent       text NOT NULL,
    uin         text NOT NULL,
    digest      text NOT NULL,
    company     text,
    emitted_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (agent, uin)
);
-- company pages read a company's units (src/data/company_capital.py)
CREATE INDEX IF NOT EXISTS emitted_company_idx ON infofin.emitted (company);
"""

#: Units loaded since they were last emitted, or never emitted; with
#: ``again``, every unit.
_PENDING = f"""
SELECT {", ".join("u." + c for c in COLUMNS)}, e.digest
FROM infofin.unit u LEFT JOIN infofin.emitted e USING (agent, uin)
WHERE (%(again)s OR e.agent IS NULL OR u.loaded_at > e.emitted_at OR e.company IS NULL)
  AND (u.agent, u.uin) > (%(agent)s, %(uin)s)
ORDER BY u.agent, u.uin
LIMIT %(limit)s
"""

#: LEIs a unit gives that are not its issuer's: Business Entity Data B.V., a
#: Dutch LEI issuer, is the LEI Solvay Finance's units give (prod, 2026-12-20).
NOT_ISSUERS = frozenset({"EVK05KS7XY1DEII3R011"})

#: Issuers named with exactly one LEI across their units.
_ISSUER_LEIS = """
SELECT issuer, min(lei) FROM infofin.unit
WHERE lei IS NOT NULL AND issuer IS NOT NULL
GROUP BY issuer HAVING count(DISTINCT lei) = 1
"""

COMPANIES_BY_LEI = issuers.COMPANIES_BY_LEI

#: Reads the listing_isin index (fontem-neo4j-sink migrations/listing_isin_index_2026_12.py);
#: without it every ISIN scans all listings.
COMPANIES_BY_ISIN = """
UNWIND $isins AS isin
MATCH (l:Listing {isin: isin})
MATCH (c:Company)-[:LISTED_AS]->(l)
WITH isin, collect(DISTINCT c) AS listed
WHERE size(listed) = 1
WITH isin, listed[0] AS c
RETURN isin, c.gmr_id AS gmr_id, c.registered_as AS registered_as, c.country AS country,
       c.lei AS company_lei
"""


@dataclass(frozen=True)
class Filer:
    """The company a unit is filed by, and what named it when the unit's own
    LEI or ISIN did not: its issuer's LEI, or a number its documents print;
    ``overruled``: the LEI or ISIN that named another, which they outrank."""

    company: str
    inferred_lei: str | None = None
    printed: str | None = None
    overruled: str | None = None


@dataclass(frozen=True)
class _Known:
    """What the graph and the documents say of a page of units."""

    by_lei: dict[str, Held]
    by_isin: dict[str, Held]
    by_issuer: dict[str, str]
    documents: Documents

    def filer(self, unit: dict) -> Filer | None:
        """The company of a unit: by its LEI, else its ISIN, else as an older one."""
        lei = unit["lei"] if unit["lei"] not in NOT_ISSUERS else None
        if lei in self.documents.overruled:
            return _instead(self.documents.overruled[lei], "lei")
        if lei in self.by_lei:
            return Filer(self.by_lei[lei].gmr_id)
        if unit["isin"] in self.by_isin:
            listed = self.by_isin[unit["isin"]]
            instead = self.documents.overrule(unit["issuer"], listed)
            return _instead(instead, "isin") if instead else Filer(listed.gmr_id)
        return None if unit["lei"] else self._older(unit)

    def _older(self, unit: dict) -> Filer | None:
        """A unit without an LEI: by its issuer's only LEI, else by the number
        its issuer's documents print."""
        lei = self.by_issuer.get(unit["issuer"])
        if lei in self.documents.overruled:
            return _instead(self.documents.overruled[lei], "lei")
        if lei in self.by_lei:
            return Filer(self.by_lei[lei].gmr_id, inferred_lei=lei)
        company = self.documents.named.get(unit["issuer"])
        return Filer(company.gmr_id, printed=company.number) if company else None


def _instead(company: issuers.Named, overruled: str) -> Filer:
    return Filer(company.gmr_id, printed=company.number, overruled=overruled)


def ensure_schema(conn: psycopg.Connection) -> None:
    """Create ``infofin.emitted`` (idempotent)."""
    with conn.transaction():
        conn.execute(EMITTED_SQL)


def pending(conn: psycopg.Connection, *, after: tuple[str, str] = ("", ""),
            limit: int = 2000, again: bool = False) -> list[dict[str, Any]]:
    """The next units to emit, in key order after ``after``; ``again``: every unit."""
    rows = conn.execute(_PENDING, {"agent": after[0], "uin": after[1], "limit": limit,
                                   "again": again})
    return [dict(zip((*COLUMNS, "digest"), r)) for r in rows]


def issuer_leis(conn: psycopg.Connection) -> dict[str, str]:
    """{issuer: lei} for the issuers DILA names with exactly one LEI (0.4 s on
    prod's 542k units)."""
    return {issuer: lei for issuer, lei in conn.execute(_ISSUER_LEIS)
            if lei not in NOT_ISSUERS}


def companies(session, units: list[dict], by_issuer: dict[str, str] | None = None,
              documents: Documents | None = None) -> dict[tuple[str, str], Filer]:
    """{(agent, uin): filer} for the units whose issuer the graph holds: by
    the unit's LEI, else by an ISIN listed for one company only, else by the
    only LEI its issuer gives (``by_issuer``), else by the number its issuer's
    documents print; an LEI or ISIN the documents overrule gives way to the
    company they name (``documents``, issuers.py)."""
    documents = documents or Documents()
    by_issuer = {k: v for k, v in (by_issuer or {}).items() if v not in NOT_ISSUERS}
    own = {u["lei"] for u in units if u["lei"] and u["lei"] not in NOT_ISSUERS}
    inferred = {by_issuer[u["issuer"]] for u in units if not u["lei"] and u["issuer"] in by_issuer}
    isins = sorted({u["isin"] for u in units if u["isin"]})
    listed = session.run(COMPANIES_BY_ISIN, isins=isins)
    by_isin = {r["isin"]: issuers.company_of(r) for r in listed}
    known = _Known(issuers.companies_by_lei(session, sorted(own | inferred)), by_isin,
                   by_issuer, documents)
    out = {}
    for u in units:
        filer = known.filer(u)
        if filer:
            out[(u["agent"], u["uin"])] = filer
    return out


def _iso(value: datetime | str | None) -> str | None:
    """An ISO timestamp, None for a placeholder (index.REAL_YEARS)."""
    if value is None:
        return None
    text = value.isoformat() if isinstance(value, datetime) else str(value)
    return text if real_date(text) else None


def _day(value: datetime | str | None) -> str | None:
    text = _iso(value)
    return text[:10] if text else None


def _joined(items: list[str] | None, sep: str) -> str | None:
    return sep.join(items) if items else None


def payload(unit: dict, filer: Filer | None) -> dict:
    """The UpsertDisclosure of a unit. What named its filer is said only where
    the unit itself did not, so the digest of every other unit stays as it was."""
    day = next(filter(None, map(_day, (unit["sent_to_market"], unit["sent_to_amf"],
                                       unit["transmitted"]))), None)
    details = {
        "issuer": unit["issuer"], "issuer_lei": unit["lei"], "issuer_isin": unit["isin"],
        "issuer_ticker": unit["ticker"], "issuer_market": unit["market"],
        "issuer_country": unit["country"], "issuer_amf_code": unit["amf_code"],
        "issuer_website": unit["website"], "issuer_regulated_site": unit["regulated_site"],
        "type_fr": unit["type_fr"], "subtype_fr": unit["subtype_fr"],
        "type_en": unit["type_en"], "subtype_en": unit["subtype_en"],
        "type_codes": _joined(unit["type_codes"], ","),
        "diffusion": unit["diffusion"], "status": unit["status"], "amends": unit["amends"],
        "distribution": _joined(unit["distribution"], " | "),
        "agent": unit["agent"], "uin": unit["uin"],
        "sent_to_amf": _iso(unit["sent_to_amf"]), "sent_to_market": _iso(unit["sent_to_market"]),
        "transmitted": _iso(unit["transmitted"]),
        "file": unit["file"], "format": unit["format"], "cac40": unit["cac40"],
        "issuer_lei_inferred": filer.inferred_lei if filer else None,
        "issuer_number_printed": filer.printed if filer else None,
        "issuer_overruled": filer.overruled if filer else None,
    }
    return builders.upsert_disclosure(
        system=SYSTEM, disclosure_id=f"{unit['agent']}/{unit['uin']}",
        company_gmr_id=filer.company if filer else None,
        disclosure_type=unit["type_code"], filed_date=day, year=int(day[:4]) if day else None,
        title=unit["title"],
        title_lang=unit["language"] if unit["language"] in ("fr", "en") else None,
        url=FILES + unit["file"] if unit["file"] else None,
        details={k: v for k, v in details.items() if v is not None})


def digest(body: dict) -> str:
    """What a payload says, hashed."""
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def record_emitted(conn: psycopg.Connection, rows: list[tuple[str, str, str, str | None]]) -> None:
    """Note (agent, uin, digest, company) as emitted."""
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO infofin.emitted (agent, uin, digest, company) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (agent, uin) DO UPDATE SET digest = excluded.digest, "
            "company = excluded.company, emitted_at = now()", rows)
