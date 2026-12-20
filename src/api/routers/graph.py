"""
Graph Explorer API Router
==========================
Endpoints for traversing the entity graph and finding paths
between entities. Used by the Cytoscape.js graph explorer UI.
"""
from __future__ import annotations

from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query

from src.api.lang import label_in, safe_lang
from src.data.graph.identity import identity_class
from src.data.graph.neo4j_client import Neo4jClient

from ..schemas.graph import (
    GraphEdge,
    GraphNode,
    GraphResponse,
    PathDetail,
    PathResponse,
)

router = APIRouter(prefix="/graph", tags=["graph"])

NODE_CAP = 500
# Always excluded FROM THE DRAWN GRAPH. REPORTED / LISTED_AS /
# CATEGORIZED_AS are internal bookkeeping.
#
# SAME_AS is excluded for a different reason, and the distinction
# matters: it is not bookkeeping, it is identity, and the traversal
# above depends on it. It is resolved BEFORE the walk (see
# _identity_class) and the class is then collapsed onto the center, so
# by the time edges are drawn a SAME_AS between two members would be a
# self-loop on a node that already represents both. Excluding it here
# keeps it out of the picture without keeping it out of the answer.
#
# CLIENT_OF / SUPPLIER_OF are the retired summary
# edges of the deleted trade-edges materialiser — the per-contract
# AWARDED / AWARDED_TO edges carry the same information (with a time
# dimension). Excluding them here is defence in depth: stale leftovers
# (or a merge tool that still re-creates them) must never resurface a
# cache the API stopped maintaining — the graph view would show totals
# the contracts list cannot reproduce.
#
# TRADED_ON ties a listing to its venue. Listings are not drawn (LISTED_AS
# is out), and a venue's walk would otherwise read every listing on it:
# 228k for Boerse Stuttgart's TP4. The venue's page lists who trades there.
_ALWAYS_EXCLUDED = {
    "REPORTED", "LISTED_AS", "CATEGORIZED_AS", "SAME_AS",
    "CLIENT_OF", "SUPPLIER_OF", "TRADED_ON",
}
_EXCLUDED = _ALWAYS_EXCLUDED
_LABEL_ID = (
    ("Company", "gmr_id"),
    ("Authority", "authority_id"),
    ("Person", "person_id"),
    ("Contract", "ted_notice_id"),
    # A national register's contract (Portugal's BASE) has no TED notice.
    ("Contract", "contract_key"),
    # disclosure_id, not tr_id: tr_id is present on ZERO Lobbyist nodes,
    # so this lookup could never match one.
    ("Lobbyist", "disclosure_id"),
    ("Politician", "person_id"),
    # The entities that gained pages of their own (2026-12-20).
    ("InvestmentFund", "gmr_id"),
    ("Venue", "mic"),
    ("LegalAct", "celex"),
    ("SanctionedEntity", "entity_id"),
    ("CohesionProject", "disclosure_id"),
)


# ── Neo4j helpers ─────────────────────────────────────────────


def _detect_entity(session, entity_id: str) -> tuple[str, str] | None:
    """Return (label, id_property) or None if entity not found."""
    for label, id_prop in _LABEL_ID:
        result = session.run(
            f"MATCH (n:{label} {{{id_prop}: $eid}}) "
            f"RETURN labels(n)[0] AS label LIMIT 1",
            eid=entity_id,
        ).single()
        if result:
            return label, id_prop
    return None


def _identity_class(session, label: str, id_prop: str, eid: str) -> list[str]:
    """Every id the consolidator has declared equivalent to this one,
    the seed included.

    The graph-store half of Virtuoso's ``(owl:sameAs|^owl:sameAs)*``.
    Not inference — reachability over one relationship type, in both
    directions, reflexive. See src/data/graph/identity.py for why the
    BFS and not ``-[:SAME_AS*0..]-`` (Cypher's ``*`` enumerates paths,
    which does not terminate usefully on a cyclic class), and why the
    TYPE and not a status property (:SAME_AS_CANDIDATE carries 304,702
    pending proposals alongside 39,193 approved).

    Asked as its own query rather than folded into the traversal: the
    class is what the collapse below keys on, so it has to be known
    before any path is read, and it is one cheap BFS over a class that
    is almost always a single node.
    """
    rows = session.run(
        identity_class(label, id_prop, param="eid", out="m")
        + f"RETURN m.{id_prop} AS id",
        eid=eid,
    ).data()
    ids = [r["id"] for r in rows if r.get("id")]
    # The seed is in the BFS output, but a class member with a null key
    # would drop out of `ids` and take the seed with it if it were the
    # only row. Belt and braces: the caller must always get its own id.
    return ids if eid in ids else [eid, *ids]


def _collapse_to(center_id: str, class_ids: set[str]):
    """Map any identity-class member's id onto the center's.

    The class is ONE entity, so it renders as one node however many
    records back it. Without this the explorer shows a duplicate beside
    the entity, joined by an edge the UI is not meant to draw, and the
    contract count on the profile disagrees with what the graph shows —
    which is exactly the eu-LISA split (three contracts on one
    Authority node, one on its twin).
    """
    def _map(node_id: str) -> str:
        return center_id if node_id in class_ids else node_id
    return _map


def _fetch_node(session, label: str, id_prop: str, eid: str) -> GraphNode:
    """Fetch a single node and convert to GraphNode."""
    rec = session.run(
        f"MATCH (n:{label} {{{id_prop}: $eid}}) RETURN n LIMIT 1",
        eid=eid,
    ).single()
    return _node_to_graph_node(rec["n"])


def _node_id(node) -> str:
    """Extract the canonical ID from a Neo4j node."""
    props = dict(node)
    return (
        props.get("gmr_id")
        or props.get("authority_id")
        or props.get("person_id")
        or props.get("ted_notice_id")
        or props.get("contract_key")
        or props.get("tr_id")
        # A lobbyist's or grant's register id, a sanctions entry's, an
        # act's CELEX number, a venue's MIC: the ids their pages are at.
        or props.get("disclosure_id")
        or props.get("entity_id")
        or props.get("celex")
        or props.get("mic")
        or str(node.element_id)
    )


def _json_safe(value):
    """Coerce a Neo4j property value into something FastAPI can JSON-
    serialize. The driver returns its own types for temporals (neo4j.
    time.DateTime, Date, Time, Duration) and those break the default
    encoder — ISO-string them. Everything else passes through.

    This started biting after the authority multilingual backfill
    began writing `multilingual_updated_at: datetime()` on every
    enriched Authority node, which the graph endpoint then tried to
    dump into a response verbatim.
    """
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    return value


def _clean_props(props: dict) -> dict:
    """Remove None values and internal IDs; JSON-safe the rest."""
    skip = {"gmr_id", "authority_id", "person_id", "ted_notice_id", "tr_id"}
    return {
        k: _json_safe(v) for k, v in props.items()
        if v is not None and k not in skip
    }


def _node_to_graph_node(node) -> GraphNode:
    """Convert a raw Neo4j node to a GraphNode."""
    labels = list(node.labels)
    label = labels[0] if labels else "Unknown"
    props = dict(node)
    nid = _node_id(node)
    display = props.get("name") or props.get("title") or nid
    return GraphNode(
        id=nid, label=display, type=label,
        properties=_clean_props(props),
    )


def _in_language(nodes: list[GraphNode], lang: str | None) -> None:
    """Label each node in the reader's language where the graph holds a
    translation of its name or title (see `label_in`), in place, keeping
    the published one as ``label_original``."""
    for node in nodes:
        label, original = label_in(node.properties, lang)
        if original:
            node.label, node.label_original = label, original


def _edge_to_graph_edge(rel) -> GraphEdge:
    """Convert a raw Neo4j relationship to a GraphEdge."""
    props = dict(rel)
    return GraphEdge(
        source=_node_id(rel.start_node),
        target=_node_id(rel.end_node),
        type=rel.type,
        properties={
            k: _json_safe(v) for k, v in props.items() if v is not None
        },
    )


def _path_to_detail(path) -> PathDetail:
    """Convert a Neo4j path to a PathDetail."""
    return PathDetail(
        length=len(path.relationships),
        node_ids=[_node_id(n) for n in path.nodes],
        edges=[_edge_to_graph_edge(r) for r in path.relationships],
    )


# ── Traversal core ───────────────────────────────────────────


def _collect_paths(result, center_node, collapse=None):
    """Extract deduplicated nodes and edges from path records.

    `collapse` maps an identity-class member's id onto the center's, so
    a merged entity renders as one node rather than as itself beside its
    duplicates. Applied BEFORE the dedup keys are computed: two members'
    edges to the same contract are one edge once the endpoints agree,
    and deduping first would keep both.
    """
    collapse = collapse or (lambda nid: nid)
    nodes_map: dict[str, GraphNode] = {center_node.id: center_node}
    edges_set: set[tuple] = set()
    edges_list: list[GraphEdge] = []

    for record in result:
        path = record["path"]
        for node in path.nodes:
            nd = _node_to_graph_node(node)
            # A class member is already represented by the center node,
            # which carries the id the caller asked about — replacing it
            # would swap the center for a duplicate mid-traversal.
            if collapse(nd.id) != nd.id:
                continue
            if nd.id not in nodes_map:
                nodes_map[nd.id] = nd
        for rel in path.relationships:
            ed = _edge_to_graph_edge(rel)
            ed.source = collapse(ed.source)
            ed.target = collapse(ed.target)
            if ed.source == ed.target:
                # Member-to-member: an edge inside the collapsed class,
                # which is now a self-loop on the center and says
                # nothing about the entity's relationships.
                continue
            edge_key = (ed.source, ed.target, ed.type)
            if edge_key not in edges_set:
                edges_set.add(edge_key)
                edges_list.append(ed)

    return nodes_map, edges_list


def _apply_date_filter(nodes_map, edges_list, since):
    """Remove Contract nodes whose publication_date is before `since`."""
    to_remove = set()
    for nid, nd in nodes_map.items():
        if nd.type != "Contract":
            continue
        pub = nd.properties.get("publication_date", "")
        # publication_date can be "2024-06-13+02:00" — compare prefix
        if pub and pub[:10] < since:
            to_remove.add(nid)

    if not to_remove:
        return nodes_map, edges_list

    nodes_map = {
        nid: nd for nid, nd in nodes_map.items() if nid not in to_remove
    }
    edges_list = [
        e for e in edges_list
        if e.source in nodes_map and e.target in nodes_map
    ]
    return nodes_map, edges_list


def _apply_filters(nodes_map, edges_list, type_filter, center_label):
    """Apply type filter and node cap, return final (nodes, edges, truncated, total)."""
    if type_filter:
        allowed = type_filter | {center_label}
        nodes_map = {
            nid: nd for nid, nd in nodes_map.items()
            if nd.type in allowed
        }
        edges_list = [
            e for e in edges_list
            if e.source in nodes_map and e.target in nodes_map
        ]

    total = len(nodes_map)
    truncated = total > NODE_CAP

    if truncated:
        kept = set(list(nodes_map.keys())[:NODE_CAP])
        nodes_map = {
            nid: nd for nid, nd in nodes_map.items() if nid in kept
        }
        edges_list = [
            e for e in edges_list
            if e.source in nodes_map and e.target in nodes_map
        ]

    return nodes_map, edges_list, truncated, total


# ── Path-finding core ────────────────────────────────────────


def _find_shortest(session, endpoints, max_depth):
    """Find the shortest path between two detected entities.

    endpoints: dict with from_label, from_prop, from_id, to_label, to_prop, to_id
    Returns (PathDetail, length) or (None, None).
    """
    result = session.run(
        f"MATCH (a:{endpoints['from_label']} "
        f"  {{{endpoints['from_prop']}: $fid}}), "
        f"      (b:{endpoints['to_label']} "
        f"  {{{endpoints['to_prop']}: $tid}}) "
        f"MATCH path = shortestPath((a)-[*..{max_depth}]-(b)) "
        f"WHERE NONE(r IN relationships(path) "
        f"  WHERE type(r) IN $excluded) "
        f"RETURN path",
        fid=endpoints["from_id"], tid=endpoints["to_id"],
        excluded=list(_ALWAYS_EXCLUDED),
    ).single()
    if not result:
        return None, None
    return _path_to_detail(result["path"]), len(result["path"].relationships)


def _find_extra_paths(session, endpoints, shortest_len, search_depth):
    """Find additional paths longer than shortest up to search_depth."""
    results = session.run(
        f"MATCH (a:{endpoints['from_label']} "
        f"  {{{endpoints['from_prop']}: $fid}}), "
        f"      (b:{endpoints['to_label']} "
        f"  {{{endpoints['to_prop']}: $tid}}) "
        f"MATCH path = (a)-[*{shortest_len + 1}..{search_depth}]-(b) "
        f"WHERE NONE(r IN relationships(path) "
        f"  WHERE type(r) IN $excluded) "
        f"  AND ALL(n IN nodes(path) "
        f"    WHERE single(x IN nodes(path) WHERE x = n)) "
        f"RETURN path ORDER BY length(path) LIMIT 9",
        fid=endpoints["from_id"], tid=endpoints["to_id"],
        excluded=list(_ALWAYS_EXCLUDED),
    ).data()
    return [_path_to_detail(rec["path"]) for rec in results]


# ── Endpoints ─────────────────────────────────────────────────


@router.get(
    "/paths/find",
    response_model=PathResponse,
    summary="Find paths between two entities",
)
@inject
# One Query() parameter per public knob, as graph_traverse below: bundling
# them into a model would hide them from FastAPI's generated /docs.
def graph_paths(  # pylint: disable=too-many-arguments,too-many-locals
    from_id: str = Query(..., alias="from", description="Source entity ID"),
    to_id: str = Query(..., alias="to", description="Target entity ID"),
    max_depth: int = Query(5, ge=1, le=6, description="Max path length"),
    extra: int = Query(2, ge=0, le=3, description="Extra hops beyond shortest"),
    lang: Annotated[str | None, Query(
        max_length=10, description="Reader's language, for the two ends' labels")] = None,
    *,
    neo4j: FromDishka[Neo4jClient],
):
    """Find shortest and near-shortest paths between two entities."""
    lang = safe_lang(lang)
    with neo4j.session() as session:
        from_det = _detect_entity(session, from_id)
        to_det = _detect_entity(session, to_id)

        if not from_det:
            raise HTTPException(404, f"Entity not found: {from_id}")
        if not to_det:
            raise HTTPException(404, f"Entity not found: {to_id}")

        from_node = _fetch_node(session, *from_det, from_id)
        to_node = _fetch_node(session, *to_det, to_id)
        _in_language([from_node, to_node], lang)

        ep = {
            "from_label": from_det[0], "from_prop": from_det[1],
            "from_id": from_id,
            "to_label": to_det[0], "to_prop": to_det[1],
            "to_id": to_id,
        }
        shortest_detail, shortest_len = _find_shortest(session, ep, max_depth)
        if not shortest_detail:
            return PathResponse(
                from_node=from_node, to_node=to_node,
                paths=[], shortest_length=None,
            )

        paths = [shortest_detail]
        search_depth = min(shortest_len + extra, max_depth)
        if search_depth > shortest_len:
            paths.extend(_find_extra_paths(
                session, ep, shortest_len, search_depth,
            ))

        return PathResponse(
            from_node=from_node, to_node=to_node,
            paths=paths, shortest_length=shortest_len,
        )


@router.get(
    "/{entity_id}",
    response_model=GraphResponse,
    summary="Traverse the entity graph from any starting node",
)
@inject
# One Query() parameter per public knob the UI exposes (depth, types, since).
# They're orthogonal — bundling them into a Pydantic model would
# break FastAPI's auto-generated /docs surface.
def graph_traverse(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    entity_id: str,
    depth: int = Query(1, ge=0, le=3, description="Traversal depth (0-3)"),
    types: str | None = Query(
        None,
        description="Comma-separated node types to include",
    ),
    since: str | None = Query(
        None,
        description="Filter contracts to those published on or after this date (YYYY-MM-DD)",
    ),
    lang: Annotated[str | None, Query(
        max_length=10, description="Reader's language, for the nodes' labels")] = None,
    *,
    neo4j: FromDishka[Neo4jClient],
):
    """Variable-depth graph traversal starting from any entity type. With
    ``lang``, contracts, grants and authorities are labelled in that
    language where translated, the published label beside it."""
    lang = safe_lang(lang)
    type_filter = (
        {t.strip() for t in types.split(",") if t.strip()}
        if types
        else None
    )

    with neo4j.session() as session:
        detected = _detect_entity(session, entity_id)
        if not detected:
            return GraphResponse(
                center=GraphNode(
                    id=entity_id, label=entity_id, type="Unknown",
                ),
                nodes=[], edges=[],
                truncated=False, total_available=0,
            )

        center_label, center_id_prop = detected
        center_node = _fetch_node(session, center_label, center_id_prop, entity_id)
        _in_language([center_node], lang)

        if depth == 0:
            return GraphResponse(
                center=center_node, nodes=[center_node], edges=[],
                truncated=False, total_available=1,
            )

        # Anchor on the whole identity class, not just the record the
        # caller named. eu-LISA is two Authority nodes the consolidator
        # merged, with three contracts on one and one on the other, so
        # traversing from a single node showed 3 while the contracts
        # list — which does resolve identity — counted 4.
        class_ids = _identity_class(
            session, center_label, center_id_prop, entity_id)
        result = session.run(
            f"MATCH (start:{center_label}) "
            f"WHERE start.{center_id_prop} IN $ids "
            f"MATCH path = (start)-[*1..{depth}]-(neighbor) "
            f"WHERE NONE(r IN relationships(path) "
            f"  WHERE type(r) IN $excluded) "
            f"RETURN path",
            ids=class_ids,
            excluded=list(_EXCLUDED),
        )

        nodes_map, edges_list = _collect_paths(
            result, center_node,
            _collapse_to(center_node.id, set(class_ids)),
        )

        # Filter contracts by date if 'since' is provided
        if since:
            nodes_map, edges_list = _apply_date_filter(
                nodes_map, edges_list, since,
            )

        nodes_map, edges_list, truncated, total = _apply_filters(
            nodes_map, edges_list, type_filter, center_label,
        )
        _in_language(list(nodes_map.values()), lang)

        return GraphResponse(
            center=center_node,
            nodes=list(nodes_map.values()),
            edges=edges_list,
            truncated=truncated,
            total_available=total,
        )
