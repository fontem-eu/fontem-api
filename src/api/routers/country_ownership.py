"""
Country Company Ownership API Router
====================================
Which companies own the companies of one country, as far as the graph
knows, and from which source each link comes:

  register   ``(:Company)-[:OWNS]->(:Company)`` from a national business
             register's FollowTheMoney export (``load_ftm``, one
             ``source_dataset`` per register). A stake of any size; the
             register names the shareholder.
  gleif      ``(:Company)-[:SUBSIDIARY_OF]->(:Company)`` from GLEIF Level 2
             (``load_gleif_relationships``): the direct or ultimate
             accounting parent a company with an LEI reported.

The corporate groups below are company-to-company. People a register names
as shareholders or board members (loaded since the owner's decision of
2026-11-25, shown since 2026-12-10) are counted apart, under ``people``:
how many companies a person owns a stake in or sits on the board of, and
how many such people. Every count is a lower bound on what is known.

Identity classes (``:SAME_AS``) are respected both ways. An owned company
held as two records (its LEI record and its register record) is counted
once: each is folded onto the smallest ``gmr_id`` among it and its direct
twins. An owner held as two records is one group: the largest owners are
resolved to their whole identity class and merged, so a parent known to
GLEIF and to a register is not listed twice.

``directors``: companies the register names as a board member of a company
in the country. Many registers' owners abroad carry no country (the FtM
export keys them by its own id), so foreign ownership is a floor too; the
answer counts those apart, as ``unknown``.
"""
from __future__ import annotations

import functools
from collections import Counter
from typing import Any

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter

from src.api.agent_tools import agent_tool
from src.api.routers.countries import _cached, _normalise, iso2
from src.data.graph.neo4j_client import Neo4jClient
from src.data.ownership_declared import SOURCES as DECLARED_SOURCES
from src.etl.registry import discover

router = APIRouter(prefix="/countries", tags=["countries"])

#: Owners resolved to their identity class before ranking; the list shows
#: the first GROUPS of them once merged.
CANDIDATES = 60
GROUPS = 15
FOREIGN = 20

#: Every ownership link into the country, with where it comes from. A self
#: loop (a GLEIF record naming itself) is no ownership.
_LINKS = """
CALL () {
  MATCH (o:Company)-[:OWNS]->(c:Company {country: $code})
  RETURN o, c, 'register' AS via
  UNION ALL
  MATCH (c:Company {country: $code})-[:SUBSIDIARY_OF]->(o:Company)
  RETURN o, c, 'gleif' AS via
}
WITH o, c, via WHERE o <> c
"""

def _fold(node: str, carry: str, alias: str) -> str:
    """Cypher binding ``alias`` to a company's identity: the smallest gmr_id
    among ``node`` and its direct twins, carrying ``carry`` along."""
    twin = f"{node}_twin"
    return (f"OPTIONAL MATCH ({node})-[:SAME_AS]-({twin}:Company)\n"
            f"WITH {carry}, reduce(m = {node}.gmr_id, x IN collect({twin}.gmr_id) | "
            f"CASE WHEN x < m THEN x ELSE m END) AS {alias}\n")


_COMPANIES = "MATCH (c:Company {country: $code}) RETURN count(c) AS n"

_COVERAGE = _LINKS + """
WITH c, collect(DISTINCT via) AS vias, collect(o.country) AS owner_countries
""" + _fold("c", "c, vias, owner_countries", "rep") + """
WITH rep, reduce(a = [], v IN collect(vias) | a + v) AS vias,
     reduce(a = [], v IN collect(owner_countries) | a + v) AS countries
RETURN count(*) AS owned,
       sum(CASE WHEN 'register' IN vias THEN 1 ELSE 0 END) AS register,
       sum(CASE WHEN 'gleif' IN vias THEN 1 ELSE 0 END) AS gleif,
       sum(CASE WHEN any(x IN countries WHERE x IS NOT NULL AND x <> $code)
                THEN 1 ELSE 0 END) AS foreign,
       sum(CASE WHEN none(x IN countries WHERE x IS NOT NULL)
                THEN 1 ELSE 0 END) AS unknown
"""

_CANDIDATES = _LINKS + """
WITH o, c, collect(DISTINCT via) AS vias
WITH o, count(c) AS n, collect({c: c, vias: vias}) AS owned
ORDER BY n DESC, o.gmr_id LIMIT $limit
UNWIND owned AS w
WITH o, w.c AS c, w.vias AS vias
""" + _fold("c", "o, c, vias", "rep") + """
RETURN o.gmr_id AS gmr_id, o.name AS name, o.country AS country, o.lei AS lei,
       collect({rep: rep, vias: vias}) AS owned
"""

_CLASSES = """
UNWIND $ids AS gid
MATCH (o:Company {gmr_id: gid})
CALL apoc.path.subgraphNodes(o, {relationshipFilter: 'SAME_AS', maxLevel: -1})
  YIELD node AS m
RETURN gid,
       [x IN collect(DISTINCT m) WHERE x:Company | x.gmr_id] AS members,
       [x IN collect(DISTINCT m) WHERE x:Authority | x.authority_id][0] AS authority_id
"""

_FOREIGN = _LINKS + """
WITH o, c WHERE o.country IS NOT NULL AND o.country <> $code
""" + _fold("c", "o, c", "rep") + _fold("o", "o, rep", "owner") + """
RETURN o.country AS country, count(DISTINCT owner) AS owners, count(DISTINCT rep) AS companies
ORDER BY companies DESC, country LIMIT $limit
"""

_DIRECTORS = """
MATCH (d:Company)-[:DIRECTOR_OF]->(c:Company {country: $code}) WHERE d <> c
RETURN count(DISTINCT c) AS companies, count(DISTINCT d) AS directors
"""

#: People a register names: shareholders (OWNS) and board members (DIRECTS).
_PEOPLE = """
CALL () { MATCH (:Person)-[:OWNS]->(c:Company {country: $code})
          RETURN count(DISTINCT c) AS companies_owned }
CALL () { MATCH (p:Person)-[:OWNS]->(:Company {country: $code})
          RETURN count(DISTINCT p) AS shareholders }
CALL () { MATCH (:Person)-[:DIRECTS]->(c:Company {country: $code})
          RETURN count(DISTINCT c) AS companies_directed }
CALL () { MATCH (p:Person)-[:DIRECTS]->(:Company {country: $code})
          RETURN count(DISTINCT p) AS board_members }
RETURN companies_owned, shareholders, companies_directed, board_members
"""

_REGISTERS = """
MATCH (o)-[r:OWNS]->(c:Company {country: $code})
WHERE r.source_dataset IS NOT NULL AND (o:Company OR o:Person)
RETURN r.source_dataset AS dataset, count(r) AS links, count(DISTINCT c) AS companies
ORDER BY links DESC
"""


#: Registers (and filings) a loader of their own brings, by dataset: their source
#: is that loader's, not an OpenSanctions export. The owners' tables of French
#: annual reports came out "fr-info-financiere, via OpenSanctions" before.
_OWN_REGISTERS = {"inpi-rne": "register_fr", "fr-info-financiere": "load_info_financiere"}


@functools.lru_cache(maxsize=1)
def _descriptions() -> dict[str, Any]:
    return {d.producer: d for d in discover()}


def sources(datasets: list[str]) -> list[dict]:
    """GLEIF, then each register this country's links come from, as the
    loaders declare them; a register no loader describes yet still gets its
    OpenSanctions page."""
    found = _descriptions()
    out = list(getattr(found.get("load_gleif_relationships"), "references", ()))
    ftm = getattr(found.get("load_ftm"), "references", ())
    declared = {d.dataset: d for d in DECLARED_SOURCES}
    for dataset in datasets:
        if dataset in _OWN_REGISTERS:
            out += getattr(found.get(_OWN_REGISTERS[dataset]), "references", ())
            continue
        if dataset in declared:      # a declared-stake source (AMF), not a register
            out.append({"name": declared[dataset].name, "url": declared[dataset].url})
            continue
        page = f"https://www.opensanctions.org/datasets/{dataset}/"
        ref = next((r for r in ftm if r.get("url") == page), None)
        out.append(ref or {"name": f"{dataset}, via OpenSanctions", "url": page})
    return out


def merge_groups(candidates: list[dict], classes: dict[str, dict]) -> list[dict[str, Any]]:
    """Owners merged across their identity classes, largest first.

    ``classes`` maps an owner's gmr_id to its class (``members``, the
    Company gmr_ids in it, and ``authority_id``, the public body in it).
    Owners whose classes share a member are one group; what they own is the
    union of what each owns, so a company both records hold counts once.
    """
    groups: dict[str, dict] = {}
    for cand in candidates:
        cls = classes.get(cand["gmr_id"]) or {}
        members = cls.get("members") or [cand["gmr_id"]]
        key = min(members)
        g = groups.setdefault(key, {"owners": [], "owned": {}, "authority_id": None,
                                    "members": len(members)})
        g["owners"].append(cand)
        g["authority_id"] = g["authority_id"] or cls.get("authority_id")
        for w in cand["owned"]:
            g["owned"].setdefault(w["rep"], set()).update(w["vias"])
    out = []
    for g in groups.values():
        # The record that speaks for the group: one with an LEI, else the
        # one that owns the most here.
        lead = max(g["owners"], key=lambda o: (o["lei"] is not None, len(o["owned"])))
        country = Counter(o["country"] for o in g["owners"] if o["country"]).most_common(1)
        code = country[0][0] if country else None
        vias = list(g["owned"].values())
        out.append({
            "gmr_id": lead["gmr_id"], "authority_id": g["authority_id"], "name": lead["name"],
            "country": code, "iso2": iso2(code) if code else None, "lei": lead["lei"],
            "owned": len(vias),
            "register": sum(1 for v in vias if "register" in v),
            "gleif": sum(1 for v in vias if "gleif" in v),
            "records": g["members"],
        })
    out.sort(key=lambda g: (-g["owned"], g["name"] or ""))
    return out


def _profile(session, code: str) -> dict[str, Any]:
    companies = session.run(_COMPANIES, code=code).single()["n"]
    coverage = session.run(_COVERAGE, code=code).single().data()
    candidates = session.run(_CANDIDATES, code=code, limit=CANDIDATES).data()
    classes = {r["gid"]: r for r in session.run(
        _CLASSES, ids=[c["gmr_id"] for c in candidates]).data()} if candidates else {}
    foreign = session.run(_FOREIGN, code=code, limit=FOREIGN).data()
    directors = session.run(_DIRECTORS, code=code).single().data()
    people = session.run(_PEOPLE, code=code).single().data()
    registers = session.run(_REGISTERS, code=code).data()
    return {
        "code": code, "iso2": iso2(code),
        "companies": companies,
        "owned": {k: coverage[k] or 0
                  for k in ("owned", "register", "gleif", "foreign", "unknown")},
        "directed": directors,
        "people": people,
        "groups": merge_groups(candidates, classes)[:GROUPS],
        "foreign_parents": [{**f, "iso2": iso2(f["country"])} for f in foreign],
        "registers": registers,
        "sources": sources([r["dataset"] for r in registers]),
    }


@router.get(
    "/{code}/ownership",
    responses={422: {"description": "the country code is not alpha-3"}},
    openapi_extra=agent_tool(
        name="country_company_ownership",
        when=("the user asks which companies or corporate groups own the most companies in "
              "a country, which countries the foreign owners of its companies come from, or "
              "how much of a country's company ownership is known"),
        group="companies"),
)
@inject
def country_ownership(code: str, *, neo4j: FromDishka[Neo4jClient]) -> dict[str, Any]:
    """Company-to-company ownership into one country: how many of its
    companies have a known corporate owner (from a national register's
    shareholders or GLEIF's accounting parents), how many of those owners
    are abroad, the largest owners by companies owned there (twins merged),
    the foreign owners' countries, companies the register names as board
    members, and (under ``people``) how many companies people own a stake in
    or sit on the board of. Counts are lower bounds."""
    code = _normalise(code)

    def compute():
        with neo4j.session() as session:
            return _profile(session, code)
    return _cached(("ownership", code), compute)
