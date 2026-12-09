"""Take back what AMF no longer asserts (``load_amf_notices --reconcile``).

A run emits each holder's latest stake. When the parser reads a holder's
name differently than before (v7 cleans "Christian Dior2&" to "Christian
Dior", "Par le même courrier, la société UBS Group AG" to "UBS Group AG"),
the stake lands on another node and the old node and edge stay: upserts
never remove anything. A reconcile re-emits every stake, then:

1. retracts each AMF OWNS edge in the graph that the run did not emit
   (``RetractRelationship``; the sink removes it only if its own
   source_dataset is amf-bdif);
2. retracts each node at an end of those edges that the run no longer uses,
   that only this loader ever upserted (every UpsertCompany/UpsertPerson
   on its IRI in the event log came from load_amf_notices), and that
   nothing else holds in the graph: no other relationship (an unreviewed
   SAME_AS the consolidator drew goes with the node), no hard identifier
   (``RetractMintedEntity``; the sink checks the same again);
3. forgets the stakes it no longer reads.

A node another loader upserted, or one something else links to, stays.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from src.amf import graph

#: The loader whose upserts mark a node as AMF's own.
PRODUCER = "load_amf_notices"
_UPSERTS = ("UpsertCompany", "UpsertPerson", "UpsertInvestmentFund")
_HARD_IDS = ("lei", "vat", "cik", "registered_as")

OWNS_CYPHER = """
MATCH (a)-[r:OWNS]->(b) WHERE r.source_dataset = $ds
RETURN CASE WHEN a:Person THEN 'Person' ELSE 'Company' END AS seg,
       a.gmr_id AS a, b.gmr_id AS b
"""

# Per label, so each lookup uses the gmr_id index.
_HOLDS_CYPHER = """
UNWIND $ids AS id
MATCH (n:{label} {{gmr_id: id}})
RETURN id,
       {hard} AS hard,
       COUNT {{ MATCH (n)-[r]-()
               WHERE NOT (type(r) = 'OWNS' AND r.source_dataset = $ds)
                 AND NOT (type(r) = 'SAME_AS' AND coalesce(r.reviewed, false) = false) }}
           AS others
"""

MINTERS_SQL = """
SELECT iri, array_agg(DISTINCT producer) FROM events.entity_events
WHERE iri = ANY(%s) AND event_type = ANY(%s)
GROUP BY iri
"""


@dataclass
class Graph:
    """What a reconcile reads: the AMF slice of the graph, what holds a node
    there, and who upserted a node according to the event log."""
    #: every AMF OWNS edge as (holder IRI, issuer IRI)
    owns: Callable[[], set[tuple[str, str]]]
    #: IRI -> why the node must stay ("identifier", "linked"), for the IRIs
    #: given that are in the graph; one free to go maps to ""
    holds: Callable[[list[str]], dict[str, str]]
    #: IRI -> the producers of its upserts in the event log
    minters: Callable[[list[str]], dict[str, set[str]]]


def owns_in_graph(session) -> set[tuple[str, str]]:
    """Every OWNS edge the AMF dataset asserts, as (holder IRI, issuer IRI)."""
    return {(f"{graph.IRI}{r['seg']}/{r['a']}", f"{graph.IRI}Company/{r['b']}")
            for r in session.run(OWNS_CYPHER, ds=graph.DATASET)}


def _by_segment(iris: list[str]) -> dict[str, list[str]]:
    """IRI segment ("Company", "Person", …) -> the gmr_ids under it."""
    out: dict[str, list[str]] = {}
    for iri in iris:
        segment, _, gid = iri.rsplit("/id/", 1)[-1].partition("/")
        out.setdefault(segment, []).append(gid)
    return out


#: The labels a segment's node may carry: a Company IRI's node may be a
#: relabeled :InvestmentFund. Other segments are never AMF's.
_LABELS = {"Company": ("Company", "InvestmentFund"), "Person": ("Person",)}


def _why(record) -> str:
    """Why a node must stay: "identifier", "linked", or "" (nothing holds it)."""
    if record["hard"]:
        return "identifier"
    if record["others"]:
        return "linked"
    return ""


def _lookups(iris: list[str], batch: int):
    """(label, segment, gmr_ids) per query: each segment's ids in batches,
    under each label its node may carry."""
    for segment, ids in _by_segment(iris).items():
        for label in _LABELS.get(segment, ()):
            for start in range(0, len(ids), batch):
                yield label, segment, ids[start:start + batch]


def holds_in_graph(session, iris: list[str], batch: int = 500) -> dict[str, str]:
    """IRI -> "identifier" (it has a hard identifier), "linked" (a relationship
    other than an AMF OWNS edge or an unreviewed SAME_AS) or "" (nothing
    holds it); IRIs not in the graph are left out."""
    hard = " OR ".join(f"n.{p} IS NOT NULL" for p in _HARD_IDS)
    out: dict[str, str] = {}
    for label, segment, ids in _lookups(iris, batch):
        cypher = _HOLDS_CYPHER.format(label=label, hard=hard)
        for record in session.run(cypher, ids=ids, ds=graph.DATASET):
            out[f"{graph.IRI}{segment}/{record['id']}"] = _why(record)
    return out


def minters_in_log(conn, iris: list[str], batch: int = 500) -> dict[str, set[str]]:
    """IRI -> the producers that ever upserted it (entity_events' (iri, seq)
    index: one lookup per IRI, never a scan by producer)."""
    out: dict[str, set[str]] = {}
    for start in range(0, len(iris), batch):
        for iri, producers in conn.execute(MINTERS_SQL, (iris[start:start + batch],
                                                         list(_UPSERTS))).fetchall():
            out[iri] = set(producers)
    return out


def _retract_edges(stale: list[tuple[str, str]], sinks: graph.Sinks, batch: int) -> None:
    from fontem_event_schemas import builders  # pylint: disable=import-outside-toplevel
    for start in range(0, len(stale), batch):
        for src, dst in stale[start:start + batch]:
            holder = src.rsplit("/", 1)[-1]
            issuer = dst.rsplit("/", 1)[-1]
            sinks.emit("RetractRelationship", graph.edge_iri(holder, "owns", issuer),
                       builders.retract_relationship(src_iri=src, dst_iri=dst, predicate="owns",
                                                     source_dataset=graph.DATASET))
        sinks.checkpoint()


def _retract_entities(iris: list[str], sinks: graph.Sinks, batch: int) -> None:
    from fontem_event_schemas import builders  # pylint: disable=import-outside-toplevel
    for start in range(0, len(iris), batch):
        for iri in iris[start:start + batch]:
            sinks.emit("RetractMintedEntity", iri, builders.retract_minted_entity(
                entity_iri=iri, source_dataset=graph.DATASET))
        sinks.checkpoint()


def _free_nodes(ends: list[str], g: Graph) -> tuple[list[str], dict[str, int]]:
    """Of the nodes no longer used, the ones to retract: upserted by this
    loader alone, in the graph, and held by nothing; and why the rest stay."""
    minters = g.minters(ends)
    ours = [iri for iri in ends if minters.get(iri) and minters[iri] <= {PRODUCER}]
    holds = g.holds(ours)
    # Only a node seen in the graph with nothing holding it: one the graph
    # does not have is left alone, its search row included.
    free = [iri for iri in ours if holds.get(iri) == ""]
    return free, {"kept_other_producer": len(ends) - len(ours),
                  "kept_identifier": sum(1 for i in ours if holds.get(i) == "identifier"),
                  "kept_linked": sum(1 for i in ours if holds.get(i) == "linked"),
                  "not_in_graph": sum(1 for i in ours if i not in holds)}


def reconcile(stakes: list[graph.Stake], state, sinks: graph.Sinks, g: Graph,
              batch: int = 500) -> dict[str, int]:
    """Re-emit every stake, then take back the edges and nodes this reading
    no longer makes (see the module docstring)."""
    produced: set[tuple[str, str]] = set()
    out = graph.run(stakes, state, sinks, batch, produced=produced)
    stale = sorted(g.owns() - produced)
    _retract_edges(stale, sinks, batch)

    used = {iri for pair in produced for iri in pair}
    free, kept = _free_nodes(sorted({iri for pair in stale for iri in pair} - used), g)
    _retract_entities(free, sinks, batch)

    read = {s.key for s in stakes}
    gone = [k for k in state.keys(graph.DATASET, "stake") if k not in read]
    state.forget(graph.DATASET, "stake", gone)
    return {**out, "edges_retracted": len(stale), "entities_retracted": len(free), **kept,
            "stakes_forgotten": len(gone)}
