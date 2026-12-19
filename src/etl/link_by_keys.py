"""Link what the graph's entities already name, by the keys they carry.

    python -m src.etl.link_by_keys                      # every link
    python -m src.etl.link_by_keys --only votes,lobby   # some
    python -m src.etl.link_by_keys --dry-run            # count, write nothing

Several loaders keep a reference to another node as a plain property: a
contract's CPV code and place of performance, a cohesion project's NUTS code,
a listing's MIC, a venue's operator LEI, a final vote's voters, the laws a
lobbyist says it follows, a sanction's legal basis and programme. Each is an
exact key of a node the graph holds, so no edge here rests on a name:

    (:Contract)-[:CLASSIFIED_AS]->(:Cpv)                    cpv
    (:Contract)-[:PERFORMED_IN]->(:NUTSRegion)              nuts
    (:CohesionProject)-[:LOCATED_IN]->(:NUTSRegion)         detail_nuts_code
    (:Listing)-[:TRADED_ON]->(:Venue)                       mic
    (:Venue)-[:OPERATED_BY]->(:Company)                     operator_lei
    (:Politician)-[:VOTED {position}]->(:ParliamentVote)    voters_* of a final vote
    (:Lobbyist)-[:FOLLOWS]->(:LegalAct|:LegislativeProcedure)
                                            acts and procedures its text cites
    (:SanctionedEntity)-[:DESIGNATED_BY]->(:LegalAct)       legal_basis
    (:SanctionedEntity)-[:CONCERNS]->(:Country)             a country programme

The job only adds what is missing and removes what the property no longer
says, so it can run any time. Its first run is the backfill; the daily run
links what the day's loads brought, a target that arrived after the node
naming it included. Every edge it writes carries source = 'link_by_keys', and
it never touches an edge without that mark.

Votes: only final votes (on the whole text) get edges, 1.3M of them on
2026-12-19. All roll calls would be 10.6M, nine in ten on amendments, which
stay as the person lists on the vote (neo4j-sink parliament.py).

Measured on prod before the first run (2026-12-19): 99.9% of contract CPV
codes and 94% of their NUTS codes are nodes (the rest are older NUTS
versions); every listed MIC is a :Venue; 2,260 of 2,264 operator LEIs are a
company; 465 of 475 distinct sanction legal bases are acts the graph holds;
2,031 lobbyists cite at least one act it holds.
"""
from __future__ import annotations

import argparse
import logging
import os
import re
import time
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Iterable, Iterator, NamedTuple

from neo4j import GraphDatabase, Query

from src.etl import gmr_id

logger = logging.getLogger(__name__)

SOURCE = "link_by_keys"
#: Nodes of a label one read looks at: a window, filtered after it, in its own
#: transaction (prod kills a transaction at 90 s; see link_entities_to_nuts).
PAGE = 50_000
#: Rows one write sends.
WRITE_BATCH = 5_000
READ_TIMEOUT = 85

# --------------------------------------------------------------------------
# Keys, without a database
# --------------------------------------------------------------------------

_CPV = re.compile(r"^\s*(\d{8})(?:-\d)?\s*$")
_NUTS = re.compile(r"^[A-Z]{2}[A-Z0-9]{1,3}$")


def cpv_code(value) -> str | None:
    """A CPV main code as the taxonomy keys it: eight digits, check digit off."""
    match = _CPV.match(str(value)) if value is not None else None
    return match[1] if match else None


def nuts_code(value) -> str | None:
    """A NUTS region code (1 to 3 levels below the country); a bare country
    code is no region."""
    code = str(value).strip().upper() if value is not None else ""
    return code if _NUTS.match(code) else None


# A sanction's legal basis as the EU's list gives it: "2019/352 (OJ L64)",
# "34/2012 (OJ L15)", once "2024//1172".
_BASIS = re.compile(r"^\s*(\d{1,4})/+(\d{1,4})\b")
# Since 2015 every act in the Official Journal's L series takes its number
# from one sequence, so (EU) 2019/352 is one act whatever its type.
_UNIFIED_FROM = 2015
_ACT_TYPES = "RLD"


def _unified(year: int, number: int) -> list[str]:
    return [f"3{year}{kind}{number:04d}" for kind in _ACT_TYPES]


def basis_celexes(basis: str | None) -> list[str]:
    """The CELEX numbers a sanction's legal basis can be: (EU) YYYY/N since
    2015, else a regulation's own N/YYYY. Only the one that is an act links."""
    match = _BASIS.match(basis or "")
    if not match:
        return []
    first, second = int(match[1]), int(match[2])
    if second > 9999:  # a corrigendum's number (2025/90279) is no act's
        return []
    if _UNIFIED_FROM <= first <= 2099:
        return _unified(first, second)
    if 1950 <= second < _UNIFIED_FROM:
        return [f"3{second}R{first:04d}"]
    return []


_KIND = {"regulation": "R", "directive": "L", "decision": "D"}
# Regulation (EU) 2024/1689, Directive (EU) 2022/2555, Decision (EU) 2022/2481.
_YEAR_FIRST = re.compile(
    r"\b(Regulation|Directive|Decision)\s*\((?:EU|EU,\s*Euratom|Euratom)\)\s*"
    r"(?:No\.?\s*)?(\d{4})/(\d{1,4})\b", re.I)
# Regulation (EC) No 1907/2006, Regulation (EU) No 1169/2011.
_NUMBER_FIRST = re.compile(
    r"\bRegulation\s*\((?:EC|EEC|EU|EC,\s*Euratom)\)\s*No\.?\s*(\d{1,4})/(\d{2,4})\b", re.I)
# Directive 2003/87/EC, Decision 2010/87/EU.
_OLD_STYLE = re.compile(
    r"\b(Directive|Decision)\s+(\d{2,4})/(\d{1,4})/(?:EU|EC|EEC|CE|UE)\b", re.I)
# 2021/0106(COD): the Parliament's procedure reference.
_PROCEDURE = re.compile(
    r"\b((?:19|20)\d{2})/(\d{4})\s*\((?:COD|CNS|NLE|APP|INI|INL|RSP|BUD|DEC|AVC|SYN|COS)\)")


def _year(value: str) -> int:
    year = int(value)
    if year < 100:
        year += 1900 if year >= 50 else 2000
    return year


def _act(kind: str, year: int, number: int) -> list[str]:
    if year >= _UNIFIED_FROM:
        return _unified(year, number)
    return [f"3{year}{kind}{number:04d}"]


def cited_acts(text: str | None) -> set[str]:
    """The CELEX numbers of the acts a text names by number. Since 2015 every
    type is tried: a filer calls NIS2 a regulation, or writes 1020/2019 for
    2019/1020; only the act the graph holds links."""
    acts: set[str] = set()
    for kind, year, number in _YEAR_FIRST.findall(text or ""):
        if 1950 <= int(year) <= 2099:  # "(EU) No 1169/2011" is number-first
            acts.update(_act(_KIND[kind.lower()], int(year), int(number)))
    for number, year in _NUMBER_FIRST.findall(text or ""):
        acts.update(_act("R", _year(year), int(number)))
    for kind, year, number in _OLD_STYLE.findall(text or ""):
        acts.update(_act(_KIND[kind.lower()], _year(year), int(number)))
    return acts


def cited_procedures(text: str | None) -> set[str]:
    """The procedure ids a text names, as :LegislativeProcedure keys them
    (2021/0106(COD) -> 2021-0106)."""
    return {f"{year}-{number}" for year, number in _PROCEDURE.findall(text or "")}


def voters(vote: dict) -> dict[str, dict]:
    """Each voter of a vote and the edge's properties: the side they voted
    and, where they asked to correct it afterwards, the side they named."""
    corrected = {pid: side for side in ("for", "against", "abstention")
                 for pid in vote.get(f"corrected_to_{side}") or []}
    out: dict[str, dict] = {}
    for side in ("for", "against", "abstention"):
        for pid in vote.get(f"voters_{side}") or []:
            out[pid] = {"position": side, "corrected_to": corrected.get(pid)}
    return out


# --------------------------------------------------------------------------
# The graph
# --------------------------------------------------------------------------

class Graph:
    """Bounded reads and batched writes on one driver."""

    def __init__(self, driver, dry_run: bool = False) -> None:
        self._driver = driver
        self.dry_run = dry_run

    def read(self, cypher: str, **params) -> list[dict]:
        """One read in its own transaction, fully fetched."""
        with self._driver.session() as session:
            return [dict(r) for r in session.run(Query(cypher, timeout=READ_TIMEOUT), **params)]

    def write(self, cypher: str, rows: list[dict], **params) -> int:
        """The rows in batches, each its own transaction; how many were sent."""
        if self.dry_run or not rows:
            return len(rows)
        for start in range(0, len(rows), WRITE_BATCH):
            with self._driver.session() as session:
                session.run(cypher, rows=rows[start:start + WRITE_BATCH], source=SOURCE,
                            **params).consume()
        return len(rows)

    def execute(self, cypher: str) -> None:
        """One write without rows."""
        if not self.dry_run:
            with self._driver.session() as session:
                session.run(cypher, source=SOURCE).consume()

    def pages(self, label: str, tail: str, **params) -> Iterator[list[dict]]:
        """The label a window at a time: ``tail`` filters a window of n and
        returns its rows. SKIP walks the label scan's own order; a node added
        during the run can shift a window, and the next run catches it."""
        total = self.read(f"MATCH (n:{label}) RETURN count(n) AS n")[0]["n"]
        for skip in range(0, total, PAGE):
            yield self.read(f"MATCH (n:{label}) WITH n SKIP $skip LIMIT $limit {tail}",
                            skip=skip, limit=PAGE, **params)


@dataclass
class Link:
    """A single-valued link: a node's key property names one target."""

    name: str
    label: str
    prop: str
    rel: str
    target: str
    target_key: str
    normalise: Callable[[object], str | None]

    def tail(self) -> str:
        """Window filter: nodes with the key whose edge to that key is missing."""
        return (f"WITH n WHERE n.{self.prop} IS NOT NULL "
                f"AND NOT EXISTS {{ (n)-[:{self.rel}]->(:{self.target} "
                f"{{ {self.target_key}: n.{self.prop} }}) }} "
                f"RETURN elementId(n) AS eid, n.{self.prop} AS value")

    def write_query(self) -> str:
        """Replace this link's earlier edge, if the key moved, then MERGE."""
        return (
            "UNWIND $rows AS row MATCH (n) WHERE elementId(n) = row.eid "
            f"CALL (n, row) {{ OPTIONAL MATCH (n)-[old:{self.rel}]->(o) "
            f"WHERE old.source = $source AND o.{self.target_key} <> row.key DELETE old }} "
            f"WITH n, row MATCH (t:{self.target} {{ {self.target_key}: row.key }}) "
            f"MERGE (n)-[r:{self.rel}]->(t) ON CREATE SET r.source = $source")


def _keys(graph: Graph, label: str, key: str) -> set[str]:
    return {r["k"] for r in graph.read(f"MATCH (t:{label}) RETURN t.{key} AS k") if r["k"]}


def link_single(graph: Graph, link: Link) -> Counter:
    """Every node of the link's label whose key names a target it lacks an
    edge to gets that edge."""
    counts: Counter = Counter()
    known = _keys(graph, link.target, link.target_key)
    for page in graph.pages(link.label, link.tail()):
        rows = []
        for row in page:
            key = link.normalise(row["value"])
            if key is None or key not in known:
                counts["not_a_target"] += 1
                continue
            rows.append({"eid": row["eid"], "key": key})
        counts["linked"] += graph.write(link.write_query(), rows)
    logger.info("%s: %s", link.name, dict(counts))
    return counts


def single_links() -> list[Link]:
    """The single-valued links, in run order."""
    return [
        Link("cpv", "Contract", "cpv", "CLASSIFIED_AS", "Cpv", "code", cpv_code),
        Link("place", "Contract", "nuts", "PERFORMED_IN", "NUTSRegion", "code", nuts_code),
        Link("cohesion_place", "CohesionProject", "detail_nuts_code", "LOCATED_IN",
             "NUTSRegion", "code", nuts_code),
        Link("venue", "Listing", "mic", "TRADED_ON", "Venue", "mic",
             lambda v: str(v).strip().upper() if v else None),
    ]


# The venue's operator by LEI: the company the LEI derives (gmr_id.from_lei),
# else the first company carrying it. The read lists the companies that carry
# it; a row whose target is None only drops the old edge.
_OPERATOR_READ = (
    "MATCH (v:Venue) WHERE v.operator_lei IS NOT NULL "
    "OPTIONAL MATCH (v)-[r:OPERATED_BY]->(c) WHERE r.source = $source "
    "WITH v, collect(c.gmr_id) AS linked "
    "RETURN elementId(v) AS eid, v.operator_lei AS lei, linked, "
    "COLLECT { MATCH (o:Company {lei: v.operator_lei}) RETURN o.gmr_id } AS holders")
_OPERATOR_WRITE = (
    "UNWIND $rows AS row MATCH (v) WHERE elementId(v) = row.eid "
    "CALL (v) { OPTIONAL MATCH (v)-[old:OPERATED_BY]->() WHERE old.source = $source "
    "DELETE old } "
    "WITH v, row CALL (row) { MATCH (c:Company {lei: row.lei}) "
    "WHERE c.gmr_id = row.target RETURN c LIMIT 1 } "
    "MERGE (v)-[r:OPERATED_BY]->(c) ON CREATE SET r.source = $source")


def operator_target(lei: str, holders: list) -> str | None:
    """The company a venue's operator LEI names: the one the LEI derives,
    else the first that carries it; None when no company carries it."""
    held = sorted(h for h in holders if h)
    gid = str(gmr_id.from_lei(lei))
    if gid in held:
        return gid
    return held[0] if held else None


def link_operators(graph: Graph) -> Counter:
    """Each venue to the company that operates it, by the operator's LEI."""
    counts: Counter = Counter()
    rows = []
    for row in graph.read(_OPERATOR_READ, source=SOURCE):
        target = operator_target(row["lei"], row["holders"])
        if target is None and not row["linked"]:
            counts["no_company"] += 1
            continue
        if target is not None and row["linked"] == [target]:
            counts["current"] += 1
            continue
        counts["linked" if target else "unlinked"] += 1
        rows.append({"eid": row["eid"], "lei": row["lei"], "target": target})
    graph.write(_OPERATOR_WRITE, rows)
    logger.info("operator: %s", dict(counts))
    return counts


# --------------------------------------------------------------------------
# Many-valued links: what the property says now, against the edges
# --------------------------------------------------------------------------

_DROP = (
    "UNWIND $rows AS row MATCH (n)-[r:{rel}]->(t) "
    "WHERE elementId(n) = row.eid AND r.source = $source AND t.{key} = row.key DELETE r")
_ADD = (
    "UNWIND $rows AS row MATCH (n) WHERE elementId(n) = row.eid "
    "MATCH (t:{label} {{ {key}: row.key }}) "
    "MERGE (n)-[r:{rel}]->(t) ON CREATE SET r.source = $source")


def _diff(rows: Iterable[dict], wanted, held_key: str) -> tuple[list[dict], list[dict]]:
    """(rows to add, rows to drop): ``wanted(row)`` against the keys the
    row's node already has an edge to."""
    add, drop = [], []
    for row in rows:
        want, held = wanted(row), set(row[held_key] or [])
        add += [{"eid": row["eid"], "key": k} for k in sorted(want - held)]
        drop += [{"eid": row["eid"], "key": k} for k in sorted(held - want)]
    return add, drop


class Many(NamedTuple):
    """A many-valued link's edge: its name in the counts, type and target."""

    name: str
    rel: str
    label: str
    key: str


def _apply(graph: Graph, counts: Counter, many: Many,
           change: tuple[list[dict], list[dict]]) -> None:
    add, drop = change
    counts[f"{many.name}_removed"] += graph.write(_DROP.format(rel=many.rel, key=many.key), drop)
    counts[f"{many.name}_added"] += graph.write(
        _ADD.format(rel=many.rel, label=many.label, key=many.key), add)


_FOLLOWS_ACT = Many("acts", "FOLLOWS", "LegalAct", "celex")
_FOLLOWS_PROCEDURE = Many("procedures", "FOLLOWS", "LegislativeProcedure", "process_id")
_DESIGNATED_BY = Many("acts", "DESIGNATED_BY", "LegalAct", "celex")
_CONCERNS = Many("countries", "CONCERNS", "Country", "code")


_LOBBY_TAIL = (
    "WITH n WHERE n.detail_eu_legislative_proposals IS NOT NULL "
    "OR EXISTS { (n)-[:FOLLOWS]->() } "
    "RETURN elementId(n) AS eid, n.detail_eu_legislative_proposals AS text, "
    "[(n)-[r:FOLLOWS]->(a:LegalAct) WHERE r.source = $source | a.celex] AS acts, "
    "[(n)-[r:FOLLOWS]->(p:LegislativeProcedure) WHERE r.source = $source | p.process_id] "
    "AS procedures")


def link_lobbyists(graph: Graph) -> Counter:
    """Each lobbyist to the acts and procedures its declared files name."""
    counts: Counter = Counter()
    acts = _keys(graph, "LegalAct", "celex")
    procedures = _keys(graph, "LegislativeProcedure", "process_id")
    for page in graph.pages("Lobbyist", _LOBBY_TAIL, source=SOURCE):
        _apply(graph, counts, _FOLLOWS_ACT,
               _diff(page, lambda r: cited_acts(r["text"]) & acts, "acts"))
        _apply(graph, counts, _FOLLOWS_PROCEDURE,
               _diff(page, lambda r: cited_procedures(r["text"]) & procedures, "procedures"))
    logger.info("lobby: %s", dict(counts))
    return counts


_SANCTION_TAIL = (
    "RETURN elementId(n) AS eid, n.legal_basis AS basis, n.sanction_regime AS regime, "
    "[(n)-[r:DESIGNATED_BY]->(a:LegalAct) WHERE r.source = $source | a.celex] AS acts, "
    "[(n)-[r:CONCERNS]->(c:Country) WHERE r.source = $source | c.code] AS countries")


def link_sanctions(graph: Graph) -> Counter:
    """Each sanctioned person or entity to the act that listed it and, for a
    country programme (UKR, IRN, SYR...), the country it concerns."""
    counts: Counter = Counter()
    acts = _keys(graph, "LegalAct", "celex")
    countries = _keys(graph, "Country", "code")
    for page in graph.pages("SanctionedEntity", _SANCTION_TAIL, source=SOURCE):
        _apply(graph, counts, _DESIGNATED_BY,
               _diff(page, lambda r: set(basis_celexes(r["basis"])) & acts, "acts"))
        _apply(graph, counts, _CONCERNS,
               _diff(page, lambda r: {r["regime"]} & countries, "countries"))
    logger.info("sanctions: %s", dict(counts))
    return counts


_VOTE_PAGE = 200
_VOTES_READ = (
    "MATCH (v:ParliamentVote) WHERE v.final = true "
    "WITH v ORDER BY v.vote_id SKIP $skip LIMIT $limit "
    "RETURN elementId(v) AS eid, v.voters_for AS voters_for, "
    "v.voters_against AS voters_against, v.voters_abstention AS voters_abstention, "
    "v.corrected_to_for AS corrected_to_for, v.corrected_to_against AS corrected_to_against, "
    "v.corrected_to_abstention AS corrected_to_abstention, "
    "[(p:Politician)-[r:VOTED]->(v) WHERE r.source = $source | "
    "[p.person_id, r.position, r.corrected_to]] AS held")
_VOTE_CLEAR = (
    "UNWIND $rows AS row MATCH (v) WHERE elementId(v) = row.eid "
    "MATCH ()-[r:VOTED]->(v) WHERE r.source = $source DELETE r")
_VOTE_ADD = (
    "UNWIND $rows AS row MATCH (v) WHERE elementId(v) = row.eid "
    "MATCH (p:Politician {person_id: row.pid}) "
    "MERGE (p)-[r:VOTED]->(v) SET r.position = row.position, "
    "r.corrected_to = row.corrected_to, r.source = $source")
# A vote no longer final keeps no member edges.
_VOTE_UNFINAL = (
    "MATCH ()-[r:VOTED]->(v:ParliamentVote) WHERE r.source = $source "
    "AND coalesce(v.final, false) = false DELETE r")


def link_votes(graph: Graph) -> Counter:
    """Each member to each final vote they took part in, with their side.
    A vote whose edges differ from its lists is rebuilt whole (reports are
    revised for months)."""
    counts: Counter = Counter()
    members = _keys(graph, "Politician", "person_id")
    total = graph.read("MATCH (v:ParliamentVote) WHERE v.final = true RETURN count(v) AS n")[0]["n"]
    for skip in range(0, total, _VOTE_PAGE):
        clear, add = [], []
        for vote in graph.read(_VOTES_READ, skip=skip, limit=_VOTE_PAGE, source=SOURCE):
            # A member the graph lacks can have no edge: compare what can be held.
            want = {pid: e for pid, e in voters(vote).items() if pid in members}
            held = {pid: {"position": pos, "corrected_to": cor} for pid, pos, cor in vote["held"]}
            if held == want:
                counts["current"] += 1
                continue
            clear.append({"eid": vote["eid"]})
            add += [{"eid": vote["eid"], "pid": pid, **edge} for pid, edge in want.items()]
        counts["votes_rebuilt"] += graph.write(_VOTE_CLEAR, clear)
        counts["edges_written"] += graph.write(_VOTE_ADD, add)
    graph.execute(_VOTE_UNFINAL)
    logger.info("votes: %s", dict(counts))
    return counts


# --------------------------------------------------------------------------

STEPS = ("cpv", "place", "cohesion_place", "venue", "operator", "votes", "lobby", "sanctions")


def run(graph: Graph, only: Iterable[str] = STEPS) -> dict:
    """The steps asked for, in order; their counts."""
    only = set(only)
    out: dict[str, dict] = {}
    t0 = time.time()
    for link in single_links():
        if link.name in only:
            out[link.name] = dict(link_single(graph, link))
    for name, step in (("operator", link_operators), ("votes", link_votes),
                       ("lobby", link_lobbyists), ("sanctions", link_sanctions)):
        if name in only:
            out[name] = dict(step(graph))
    out["elapsed_s"] = round(time.time() - t0, 1)
    return out


def main(argv=None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--only", default=",".join(STEPS),
                        help=f"comma-separated steps of {', '.join(STEPS)}")
    parser.add_argument("--dry-run", action="store_true", help="count, write nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    unknown = set(args.only.split(",")) - set(STEPS)
    if unknown:
        parser.error(f"unknown steps: {', '.join(sorted(unknown))}")
    driver = GraphDatabase.driver(os.environ.get("NEO4J_URI", "bolt://neo4j:7687"),
                                  auth=(os.environ.get("NEO4J_USER", "neo4j"),
                                        os.environ.get("NEO4J_PASSWORD", "")))
    try:
        summary = run(Graph(driver, dry_run=args.dry_run), args.only.split(","))
    finally:
        driver.close()
    logger.info("link_by_keys: %s", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
