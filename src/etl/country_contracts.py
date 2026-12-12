"""What public contracts a country's buyers awarded, for its country page.

One profile per country, nightly, into ``search.country_contracts``; the
country page's Public contracts tab reads it
(src/api/routers/country_contracts.py). Counting France's contracts alone
reads two million nodes, far too much for a request.

Contracts are counted as everywhere else (_value_quality): each once, the
TED copy where a national register has it too, money only where it is
trusted. Per year and per where the contract is published:

  ted        in TED, not found in the country's register (or it has none)
  both       in TED, and matched to the register (``COVERED_BY``)
  register   only in the register: Portugal's BASE, France's DECP

``no_call`` counts contracts awarded without a call for tenders, out of the
``call_known`` ones whose procedure says. It is read from the procedure, not
from the contract's ``is_no_call`` flag: the flag also marks TED's "other
single-stage procedure", which says nothing about a call, and is missing on
France's "procédure adaptée", which needs one and is half of DECP.
``framework`` is the part of the money that is framework agreements: what may
be bought under one, not what was.

Run by the rank job (src/etl/search_rank.py), after the figures: the
largest buyers are read from ``search.entity_figures``. The largest
suppliers are companies of any country, by the contracts won from this
country's buyers; every member of a winning group counts as having won it.

Usage (alone; the rank job runs it every night):
    python -m src.etl.search_rank --countries-only
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone

import psycopg
from neo4j import GraphDatabase, READ_ACCESS

from src.data.graph._value_quality import (
    canonical_count, canonical_predicate, trusted_value, trusted_value_sum,
)
from src.data.sitemap_lists import COUNTRIES
from src.etl.search_store import now_iso, set_state

logger = logging.getLogger(__name__)

#: Buyers per graph transaction. France's average 80 contracts each, its
#: largest 20,000; prod ends a transaction after 90 s.
BUYERS_PAGE = 300

#: The first year shown. TED's structured data starts in 2011.
FIRST_YEAR = 2011

#: How many buyers and suppliers a profile lists, and how many candidate
#: suppliers are recounted over their whole identity before ranking.
TOP = 10
CANDIDATES = 60

DDL = """
CREATE TABLE IF NOT EXISTS search.country_contracts (
    country     text        PRIMARY KEY,
    computed_at timestamptz NOT NULL DEFAULT now(),
    profile     jsonb       NOT NULL
)
"""

#: Whether a contract was awarded without a call for tenders: true, false, or
#: null where its procedure does not say.
_NO_CALL = """CASE
          WHEN ct.procedure_type = 'neg-wo-call' THEN true
          WHEN ct.procedure_type STARTS WITH 'oth-' THEN null
          WHEN ct.procedure_type IS NOT NULL THEN false
          WHEN toLower(ct.procedure_type_raw) STARTS WITH 'procédure adaptée' THEN false
          END"""

_BUYERS = "MATCH (a:Authority) WHERE a.country = $code RETURN a.authority_id AS id ORDER BY id"

#: The contracts of one page of buyers. One that two of the country's
#: buyers awarded together belongs to the first of them.
_PAGE_CONTRACTS = f"""
UNWIND $ids AS id
MATCH (a:Authority {{authority_id: id}})-[:AWARDED]->(ct:Contract)
WHERE {canonical_predicate('ct')}
  AND NOT EXISTS {{
    MATCH (b:Authority)-[:AWARDED]->(ct)
    WHERE b.country = $code AND b.authority_id < a.authority_id }}
WITH DISTINCT ct
"""

_YEARS = _PAGE_CONTRACTS + f"""
WITH toInteger(left(toString(coalesce(ct.signed_date, ct.publication_date)), 4)) AS year,
     CASE WHEN ct.source IS NOT NULL THEN 'register'
          WHEN EXISTS {{ (ct)<-[:COVERED_BY]-(:Contract) }} THEN 'both'
          ELSE 'ted' END AS published,
     ct.source AS source, {_NO_CALL} AS no_call,
     coalesce(ct.is_framework, false) AS framework,
     coalesce({trusted_value('ct')}, 0) AS eur
RETURN year, published, source, no_call, framework, count(*) AS contracts, sum(eur) AS eur
"""

_WINNERS = _PAGE_CONTRACTS + f"""
MATCH (ct)-[:AWARDED_TO]->(c:Company)
WITH DISTINCT ct, c
RETURN c.gmr_id AS id, sum(coalesce({trusted_value('ct')}, 0)) AS eur
"""

#: One supplier over all its records, as its page counts it, but only the
#: contracts of this country's buyers.
_RECOUNT = f"""
UNWIND $clusters AS cl
CALL (cl) {{
  UNWIND cl.ids AS id
  MATCH (c:Company {{gmr_id: id}})<-[:AWARDED_TO]-(ct:Contract)
  WHERE EXISTS {{ MATCH (a:Authority)-[:AWARDED]->(ct) WHERE a.country = $code }}
  WITH DISTINCT ct
  RETURN {canonical_count('ct')} AS contracts, {trusted_value_sum('ct')} AS eur
}}
RETURN cl.k AS k, contracts, eur
"""

_NAMES = {
    "company": "UNWIND $ids AS id MATCH (n:Company {gmr_id: id}) "
               "RETURN id, n.name AS name, n.country AS country",
    "authority": "UNWIND $ids AS id MATCH (n:Authority {authority_id: id}) "
                 "RETURN id, n.name AS name, n.country AS country",
}

#: The largest buyers: one record per identity, the one a search shows.
_TOP_BUYERS = """
WITH one AS (
  SELECT DISTINCT ON (coalesce(l.cluster_id, l.entity_id))
         l.entity_id, f.contracts, f.value_eur
    FROM search.entity_lex l
    JOIN search.entity_figures f USING (entity_type, entity_id)
   WHERE l.entity_type = 'authority' AND l.country = %(code)s
   ORDER BY coalesce(l.cluster_id, l.entity_id), l.member_importance DESC, l.entity_id
)
SELECT entity_id, contracts, value_eur FROM one
 ORDER BY value_eur DESC, contracts DESC, entity_id LIMIT %(top)s
"""

#: Every record of the identities these companies belong to.
_CLUSTERS = """
WITH asked AS (
  SELECT entity_id, cluster_id FROM search.entity_lex
   WHERE entity_type = 'company' AND entity_id = ANY(%(ids)s)
)
SELECT a.entity_id, coalesce(l.entity_id, a.entity_id), coalesce(a.cluster_id, a.entity_id)
  FROM asked a
  LEFT JOIN search.entity_lex l
    ON l.entity_type = 'company' AND l.cluster_id = a.cluster_id
"""


@dataclass
class _Sum:
    contracts: int = 0
    eur: float = 0.0

    def add(self, contracts: int, eur: float) -> None:
        self.contracts += contracts
        self.eur += eur

    def out(self) -> dict:
        return {"contracts": self.contracts, "value_eur": round(self.eur, 2)}


@dataclass
class _Year:
    ted: _Sum = field(default_factory=_Sum)
    both: _Sum = field(default_factory=_Sum)
    register: _Sum = field(default_factory=_Sum)
    no_call: _Sum = field(default_factory=_Sum)
    call_known: _Sum = field(default_factory=_Sum)
    framework: _Sum = field(default_factory=_Sum)

    def add(self, row: dict) -> None:
        amount = (row["contracts"], row["eur"])
        getattr(self, row["published"]).add(*amount)
        if row["no_call"] is not None:
            self.call_known.add(*amount)
            if row["no_call"]:
                self.no_call.add(*amount)
        if row["framework"]:
            self.framework.add(*amount)

    def out(self) -> dict:
        return {f.name: getattr(self, f.name).out() for f in fields(self)}


def _pages(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _read(driver, query: str, **params) -> list[dict]:
    with driver.session(default_access_mode=READ_ACCESS) as session:
        return [dict(r) for r in session.run(query, **params)]


def _scan(driver, code: str) -> tuple[dict[int, _Year], dict[str, float], set[str], int]:
    """Every contract of the country's buyers: by year, what each company
    record won, the registers seen, and how many buyers there are."""
    buyers = [r["id"] for r in _read(driver, _BUYERS, code=code) if r["id"]]
    years: dict[int, _Year] = defaultdict(_Year)
    won: dict[str, float] = defaultdict(float)
    registers: set[str] = set()
    this_year = datetime.now(timezone.utc).year
    for ids in _pages(buyers, BUYERS_PAGE):
        for row in _read(driver, _YEARS, ids=ids, code=code):
            if row["source"]:
                registers.add(row["source"])
            # A year before TED's data or still to come is a typing error.
            if row["year"] and FIRST_YEAR <= row["year"] <= this_year:
                years[row["year"]].add(row)
        for row in _read(driver, _WINNERS, ids=ids, code=code):
            won[row["id"]] += row["eur"]
    return years, won, registers, len(buyers)


def _named(driver, kind: str, rows: list[dict]) -> list[dict]:
    names = {r["id"]: r for r in _read(driver, _NAMES[kind], ids=[r["id"] for r in rows])}
    return [{**row, "name": names[row["id"]]["name"], "country": names[row["id"]]["country"]}
            for row in rows if row["id"] in names]


def _top_buyers(conn: psycopg.Connection, driver, code: str) -> list[dict]:
    rows = conn.execute(_TOP_BUYERS, {"code": code, "top": TOP}).fetchall()
    return _named(driver, "authority", [
        {"id": r[0], "contracts": r[1], "value_eur": round(r[2], 2)} for r in rows])


def _top_suppliers(conn: psycopg.Connection, driver, code: str,
                   won: dict[str, float]) -> list[dict]:
    """The companies that won most from the country's buyers.

    Records of one company are added up to choose candidates, then each
    candidate is counted again over all its records at once: one contract
    often names two of them."""
    ids = sorted(won, key=lambda i: (-won[i], i))[:CANDIDATES * 20]
    members: dict[str, set[str]] = defaultdict(set)
    key_of = {i: i for i in ids}
    for asked, member, key in conn.execute(_CLUSTERS, {"ids": ids}).fetchall():
        key_of[asked] = key
        members[key].add(member)
    total: dict[str, float] = defaultdict(float)
    best: dict[str, str] = {}
    for i in ids:  # largest first, so the first record seen stands for the company
        total[key_of[i]] += won[i]
        members[key_of[i]].add(i)
        best.setdefault(key_of[i], i)
    chosen = sorted(total, key=lambda k: (-total[k], k))[:CANDIDATES]
    counted = _read(driver, _RECOUNT, code=code, clusters=[
        {"k": k, "ids": sorted(members[k])} for k in chosen])
    counted.sort(key=lambda r: (-r["eur"], r["k"]))
    return _named(driver, "company", [
        {"id": best[r["k"]], "contracts": r["contracts"], "value_eur": round(r["eur"], 2)}
        for r in counted[:TOP]])


def profile(conn: psycopg.Connection, driver, code: str) -> dict | None:
    """One country's profile; None when its buyers awarded nothing known."""
    years, won, registers, buyers = _scan(driver, code)
    if not years:
        return None
    return {
        "code": code,
        "registers": sorted(registers),
        "buyers": buyers,
        "years": [{"year": y, **years[y].out()} for y in sorted(years)],
        "top_buyers": _top_buyers(conn, driver, code),
        "top_suppliers": _top_suppliers(conn, driver, code, won),
    }


def rebuild(conn: psycopg.Connection, driver, codes: tuple[str, ...] = COUNTRIES) -> dict:
    """Every country's profile, each committed as it is done. Returns the
    state ``lex_state['country_contracts']`` records."""
    started = time.monotonic()
    conn.execute(DDL)
    conn.commit()
    contracts = {}
    for code in codes:
        found = profile(conn, driver, code)
        if found is None:
            conn.execute("DELETE FROM search.country_contracts WHERE country = %s", (code,))
        else:
            conn.execute(
                """INSERT INTO search.country_contracts (country, computed_at, profile)
                   VALUES (%s, now(), %s::jsonb)
                   ON CONFLICT (country) DO UPDATE
                      SET computed_at = EXCLUDED.computed_at, profile = EXCLUDED.profile""",
                (code, json.dumps(found)))
            contracts[code] = sum(y[p]["contracts"] for y in found["years"]
                                  for p in ("ted", "both", "register"))
        conn.commit()
        logger.info("countries: %s %d contracts", code, contracts.get(code, 0))
    state = {"computed_at": now_iso(), "contracts": contracts,
             "duration_s": round(time.monotonic() - started, 1)}
    set_state(conn, "country_contracts", state)
    conn.commit()
    return state


def countries(dsn: str) -> dict:
    """The step as the rank job runs it."""
    driver = GraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]),
    )
    try:
        with psycopg.connect(dsn) as conn:
            return rebuild(conn, driver)
    finally:
        driver.close()


def countries_summary(state: dict) -> str:
    """The run summary's line."""
    return (f"countries: {len(state['contracts'])} profiles, "
            f"{sum(state['contracts'].values())} contracts in {state['duration_s']} s")
