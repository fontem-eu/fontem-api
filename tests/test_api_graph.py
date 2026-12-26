"""
Graph Explorer API — Unit Tests
=================================
Tests for GET /graph/{entity_id} and GET /graph/paths/find.
Mocks the Neo4j client to avoid real database access.

GE-API-01 through GE-API-10 from the test plan.
"""
from __future__ import annotations

# Per-test `def handler(query, **kwargs)` stubs mirror Neo4j's session.run
# signature exactly; **kwargs is the protocol shape, not always read by the
# stub. Disabling unused-argument file-wide keeps the stub signatures honest.
# pylint: disable=missing-function-docstring,redefined-outer-name,unused-argument

from datetime import datetime, timezone
from unittest.mock import MagicMock

from tests.dishka_fixtures import make_test_client, cleanup_dishka


# ── Fake Neo4j objects ─────────────────────────────────────────


class FakeNode:
    """Mimics a neo4j.graph.Node (supports dict(node) via keys/getitem)."""

    def __init__(self, labels: list[str], props: dict, element_id: str = "0"):
        self._labels = frozenset(labels)
        self._props = dict(props)
        self._element_id = element_id

    @property
    def labels(self):
        return self._labels

    @property
    def element_id(self):
        return self._element_id

    def keys(self):
        return self._props.keys()

    def __getitem__(self, key):
        return self._props[key]

    def __iter__(self):
        return iter(self._props.keys())

    def __len__(self):
        return len(self._props)

    def items(self):
        return self._props.items()

    def get(self, key, default=None):
        return self._props.get(key, default)


class FakeRelationship:
    """Mimics a neo4j.graph.Relationship (supports dict(rel) via keys/getitem)."""

    def __init__(self, start: FakeNode, end: FakeNode, rel_type: str, props=None):
        self._start = start
        self._end = end
        self._type = rel_type
        self._props = props or {}

    @property
    def start_node(self):
        return self._start

    @property
    def end_node(self):
        return self._end

    @property
    def type(self):
        return self._type

    def keys(self):
        return self._props.keys()

    def __getitem__(self, key):
        return self._props[key]

    def __iter__(self):
        return iter(self._props.keys())

    def __len__(self):
        return len(self._props)

    def items(self):
        return self._props.items()


class FakePath:
    """Mimics a neo4j.graph.Path."""

    def __init__(self, nodes: list[FakeNode], rels: list[FakeRelationship]):
        self._nodes = nodes
        self._rels = rels

    @property
    def nodes(self):
        return self._nodes

    @property
    def relationships(self):
        return self._rels


# ── Test data ────────────────────────────────────────────────

COMPANY_A = FakeNode(["Company"], {"gmr_id": "comp-aaa", "name": "Acme Corp", "country": "FRA"})
COMPANY_B = FakeNode(["Company"], {"gmr_id": "comp-bbb", "name": "Beta Ltd", "country": "DEU"})
COMPANY_C = FakeNode(["Company"], {"gmr_id": "comp-ccc", "name": "Gamma Inc", "country": "USA"})
AUTH_X = FakeNode(
    ["Authority"],
    {"authority_id": "auth-xxx", "name": "Ville de Paris", "country": "FRA"},
)
PERSON_P = FakeNode(["Person"], {"person_id": "per-ppp", "name": "Dupont", "first_name": "Jean"})
CONTRACT_1 = FakeNode(["Contract"], {
    "ted_notice_id": "con-111", "title": "Road works", "value_eur": 500000,
})
CONTRACT_2 = FakeNode(["Contract"], {
    "ted_notice_id": "con-222", "title": "IT Services", "value_eur": 200000,
})

REL_AWARDED = FakeRelationship(AUTH_X, CONTRACT_1, "AWARDED", {"date": "2024-06-15"})
REL_AWARDED_TO = FakeRelationship(CONTRACT_1, COMPANY_A, "AWARDED_TO")
REL_DIRECTS = FakeRelationship(PERSON_P, COMPANY_A, "DIRECTS", {"role": "CEO", "current": True})
REL_SUBSIDIARY = FakeRelationship(COMPANY_B, COMPANY_A, "SUBSIDIARY_OF")
REL_AWARDED2 = FakeRelationship(AUTH_X, CONTRACT_2, "AWARDED")
REL_AWARDED_TO2 = FakeRelationship(CONTRACT_2, COMPANY_B, "AWARDED_TO")


class FakeResult:
    """Wraps a single record or a list of records."""

    def __init__(self, record):
        self._record = record

    def single(self):
        return self._record

    def data(self):
        if self._record is None:
            return []
        if isinstance(self._record, list):
            return self._record
        return [self._record]

    def __iter__(self):
        """Support `for record in result` iteration."""
        items = self.data()
        return iter(items)


def _make_detect_handler(known_entities: dict):
    """Build a session.run handler that detects entities and traverses.

    known_entities maps entity_id → (FakeNode, label, id_prop).
    """
    def handler(query, **kwargs):  # pylint: disable=too-many-return-statements
        # Entity detection queries
        if "labels(n)[0]" in query:
            eid = kwargs.get("eid")
            if eid in known_entities:
                node, label, _ = known_entities[eid]
                return FakeResult({"label": label})
            return FakeResult(None)

        # Single node fetch
        if "RETURN n LIMIT 1" in query:
            eid = kwargs.get("eid")
            if eid in known_entities:
                node = known_entities[eid][0]
                return FakeResult({"n": node})
            return FakeResult(None)

        return FakeResult(None)

    return handler


# ── Fixtures ──────────────────────────────────────────────────


class FakeNeo4jClient:  # pylint: disable=too-few-public-methods
    """Mock Neo4j client whose session.run is programmable."""

    def __init__(self, run_handler):
        self._handler = run_handler

    def session(self):
        sess = MagicMock()
        sess.run = self._handler
        sess.__enter__ = lambda s: s
        sess.__exit__ = lambda s, *a: None
        return sess


# ── GE-API-01: Depth 0 returns only center node ──────────────


def test_depth_0_returns_center_only():
    entities = {"comp-aaa": (COMPANY_A, "Company", "gmr_id")}

    def handler(query, **kwargs):
        if "labels(n)[0]" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"label": entities[eid][1]})
            return FakeResult(None)
        if "RETURN n LIMIT 1" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"n": entities[eid][0]})
            return FakeResult(None)
        return FakeResult(None)

    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/comp-aaa?depth=0")
    cleanup_dishka()
    assert resp.status_code == 200
    body = resp.json()
    assert body["center"]["id"] == "comp-aaa"
    assert len(body["nodes"]) == 1
    assert len(body["edges"]) == 0
    assert body["truncated"] is False


# ── GE-API-02: Depth 1 returns direct relationships ──────────


def test_depth_1_returns_neighbors():
    entities = {
        "comp-aaa": (COMPANY_A, "Company", "gmr_id"),
    }

    # Two paths from center: Company → Contract → Authority
    path1 = FakePath(
        [COMPANY_A, CONTRACT_1],
        [REL_AWARDED_TO],
    )
    path2 = FakePath(
        [COMPANY_A, CONTRACT_1, AUTH_X],
        [REL_AWARDED_TO, REL_AWARDED],
    )

    def handler(query, **kwargs):
        if "labels(n)[0]" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"label": entities[eid][1]})
            return FakeResult(None)
        if "RETURN n LIMIT 1" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"n": entities[eid][0]})
            return FakeResult(None)
        if "RETURN path" in query:
            return FakeResult([{"path": path1}, {"path": path2}])
        return FakeResult(None)

    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/comp-aaa?depth=1")
    cleanup_dishka()
    assert resp.status_code == 200
    body = resp.json()
    node_ids = {n["id"] for n in body["nodes"]}
    assert "comp-aaa" in node_ids
    assert "con-111" in node_ids
    assert "auth-xxx" in node_ids
    assert len(body["edges"]) >= 1


# ── GE-API-03: Type filter excludes unwanted types ────────────


def test_type_filter_excludes_types():
    entities = {
        "comp-aaa": (COMPANY_A, "Company", "gmr_id"),
    }

    paths = [
        {"path": FakePath(
            [COMPANY_A, CONTRACT_1, AUTH_X],
            [REL_AWARDED_TO, REL_AWARDED],
        )},
        {"path": FakePath(
            [COMPANY_A, PERSON_P],
            [REL_DIRECTS],
        )},
    ]

    def handler(query, **kwargs):
        if "labels(n)[0]" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"label": entities[eid][1]})
            return FakeResult(None)
        if "RETURN n LIMIT 1" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"n": entities[eid][0]})
            return FakeResult(None)
        if "RETURN path" in query:
            return FakeResult(paths)
        return FakeResult(None)

    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/comp-aaa?depth=1&types=Company,Contract")
    cleanup_dishka()
    body = resp.json()
    types_in_result = {n["type"] for n in body["nodes"]}
    assert "Company" in types_in_result
    assert "Contract" in types_in_result
    assert "Authority" not in types_in_result
    assert "Person" not in types_in_result


# ── GE-API-04: Response capped at 500 nodes ──────────────────


def test_response_capped_at_500():
    entities = {
        "comp-aaa": (COMPANY_A, "Company", "gmr_id"),
    }

    # Generate 600 fake paths, each to a different contract node
    big_paths = []
    for i in range(600):
        cid = f"con-{i:04d}"
        node = FakeNode(["Contract"], {"ted_notice_id": cid, "title": f"C{i}"})
        rel = FakeRelationship(node, COMPANY_A, "AWARDED_TO")
        big_paths.append({"path": FakePath([COMPANY_A, node], [rel])})

    def handler(query, **kwargs):
        if "labels(n)[0]" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"label": entities[eid][1]})
            return FakeResult(None)
        if "RETURN n LIMIT 1" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"n": entities[eid][0]})
            return FakeResult(None)
        if "RETURN path" in query:
            return FakeResult(big_paths)
        return FakeResult(None)

    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/comp-aaa?depth=1")
    cleanup_dishka()
    body = resp.json()
    assert body["truncated"] is True
    assert len(body["nodes"]) <= 500
    assert body["total_available"] > 500
    # Center node is always included
    assert any(n["id"] == "comp-aaa" for n in body["nodes"])


# ── GE-API-05: Unknown entity returns empty graph ─────────────


def test_unknown_entity_returns_empty():
    def handler(_query, **_kwargs):
        return FakeResult(None)

    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/no-such-id?depth=1")
    cleanup_dishka()
    assert resp.status_code == 200
    body = resp.json()
    assert body["center"]["type"] == "Unknown"
    assert body["nodes"] == []
    assert body["edges"] == []
    assert body["total_available"] == 0


# ── GE-API-06: Depth > 3 returns 422 ─────────────────────────


def test_depth_over_3_returns_422():
    def handler(_query, **_kwargs):
        return FakeResult(None)

    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/comp-aaa?depth=4")
    cleanup_dishka()
    assert resp.status_code == 422


# ── GE-API-07: Entry from Authority ───────────────────────────


def test_entry_from_authority():
    entities = {
        "auth-xxx": (AUTH_X, "Authority", "authority_id"),
    }

    paths = [
        {"path": FakePath(
            [AUTH_X, CONTRACT_1, COMPANY_A],
            [REL_AWARDED, REL_AWARDED_TO],
        )},
    ]

    def handler(query, **kwargs):
        if "labels(n)[0]" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"label": entities[eid][1]})
            return FakeResult(None)
        if "RETURN n LIMIT 1" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"n": entities[eid][0]})
            return FakeResult(None)
        if "RETURN path" in query:
            return FakeResult(paths)
        return FakeResult(None)

    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/auth-xxx?depth=1")
    cleanup_dishka()
    body = resp.json()
    assert body["center"]["id"] == "auth-xxx"
    assert body["center"]["type"] == "Authority"
    node_types = {n["type"] for n in body["nodes"]}
    assert "Contract" in node_types
    assert "Company" in node_types


# ── GE-API-08: Entry from Person ──────────────────────────────


def test_entry_from_person():
    entities = {
        "per-ppp": (PERSON_P, "Person", "person_id"),
    }

    paths = [
        {"path": FakePath(
            [PERSON_P, COMPANY_A],
            [REL_DIRECTS],
        )},
    ]

    def handler(query, **kwargs):
        if "labels(n)[0]" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"label": entities[eid][1]})
            return FakeResult(None)
        if "RETURN n LIMIT 1" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"n": entities[eid][0]})
            return FakeResult(None)
        if "RETURN path" in query:
            return FakeResult(paths)
        return FakeResult(None)

    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/per-ppp?depth=1")
    cleanup_dishka()
    body = resp.json()
    assert body["center"]["id"] == "per-ppp"
    assert body["center"]["type"] == "Person"
    node_types = {n["type"] for n in body["nodes"]}
    assert "Company" in node_types


# ── GE-API-09: Path finding — shortest path ──────────────────


def _make_path_handler(entities, shortest, extra_paths=None):
    """Build a handler that supports entity detection + path queries."""
    base = _make_detect_handler(entities)

    def handler(query, **kwargs):
        if "shortestPath" in query:
            return FakeResult({"path": shortest})
        if "LIMIT 9" in query:
            return FakeResult(
                [{"path": p} for p in extra_paths] if extra_paths else [],
            )
        return base(query, **kwargs)

    return handler


def test_path_finding_shortest():
    entities = {
        "per-ppp": (PERSON_P, "Person", "person_id"),
        "auth-xxx": (AUTH_X, "Authority", "authority_id"),
    }
    shortest = FakePath(
        [PERSON_P, COMPANY_A, CONTRACT_1, AUTH_X],
        [REL_DIRECTS, REL_AWARDED_TO, REL_AWARDED],
    )

    handler = _make_path_handler(entities, shortest)
    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/paths/find?from=per-ppp&to=auth-xxx")
    cleanup_dishka()
    assert resp.status_code == 200
    body = resp.json()
    assert body["from_node"]["id"] == "per-ppp"
    assert body["to_node"]["id"] == "auth-xxx"
    assert body["shortest_length"] == 3
    assert len(body["paths"]) >= 1
    assert body["paths"][0]["length"] == 3


# ── GE-API-10: Path finding — extra paths within shortest+2 ──


def test_path_finding_extra_paths():
    entities = {
        "per-ppp": (PERSON_P, "Person", "person_id"),
        "auth-xxx": (AUTH_X, "Authority", "authority_id"),
    }
    shortest = FakePath(
        [PERSON_P, COMPANY_A, CONTRACT_1, AUTH_X],
        [REL_DIRECTS, REL_AWARDED_TO, REL_AWARDED],
    )
    alt_path = FakePath(
        [PERSON_P, COMPANY_A, COMPANY_B, CONTRACT_2, AUTH_X],
        [REL_DIRECTS, REL_SUBSIDIARY, REL_AWARDED_TO2, REL_AWARDED2],
    )

    handler = _make_path_handler(entities, shortest, extra_paths=[alt_path])
    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/paths/find?from=per-ppp&to=auth-xxx&extra=2")
    cleanup_dishka()
    body = resp.json()
    assert body["shortest_length"] == 3
    assert len(body["paths"]) == 2
    # First path is shortest (3 hops), second is longer (4 hops)
    assert body["paths"][0]["length"] == 3
    assert body["paths"][1]["length"] == 4


# ── GE-API-11: Since filter excludes old contracts ────────────


def test_since_filter_excludes_old_contracts():
    entities = {
        "comp-aaa": (COMPANY_A, "Company", "gmr_id"),
    }

    old_contract = FakeNode(["Contract"], {
        "ted_notice_id": "con-old",
        "title": "Old project",
        "publication_date": "2020-06-15+02:00",
    })
    new_contract = FakeNode(["Contract"], {
        "ted_notice_id": "con-new",
        "title": "New project",
        "publication_date": "2025-03-01+02:00",
    })
    rel_old = FakeRelationship(old_contract, COMPANY_A, "AWARDED_TO")
    rel_new = FakeRelationship(new_contract, COMPANY_A, "AWARDED_TO")

    paths = [
        {"path": FakePath([COMPANY_A, old_contract], [rel_old])},
        {"path": FakePath([COMPANY_A, new_contract], [rel_new])},
    ]

    def handler(query, **kwargs):
        if "labels(n)[0]" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"label": entities[eid][1]})
            return FakeResult(None)
        if "RETURN n LIMIT 1" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"n": entities[eid][0]})
            return FakeResult(None)
        if "RETURN path" in query:
            return FakeResult(paths)
        return FakeResult(None)

    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/comp-aaa?depth=1&since=2024-01-01")
    cleanup_dishka()
    body = resp.json()
    node_ids = {n["id"] for n in body["nodes"]}
    # New contract should be present, old one filtered out
    assert "con-new" in node_ids
    assert "con-old" not in node_ids


# ── Excluded rel types ─────────────────────────────────────────


def test_traversal_excludes_only_internal_bookkeeping_rels():
    """Internal-bookkeeping rels (REPORTED / LISTED_AS / CATEGORIZED_AS
    / SAME_AS) and the RETIRED trade-summary rels (CLIENT_OF /
    SUPPLIER_OF, whose materialiser was deleted) are filtered out of
    the explorer. AWARDED / AWARDED_TO must come through so contract
    relationships stay visible."""
    entities = {
        "comp-aaa": (COMPANY_A, "Company", "gmr_id"),
    }

    def handler(query, **kwargs):
        if "labels(n)[0]" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"label": entities[eid][1]})
            return FakeResult(None)
        if "RETURN n LIMIT 1" in query:
            eid = kwargs.get("eid")
            if eid in entities:
                return FakeResult({"n": entities[eid][0]})
            return FakeResult(None)
        if "RETURN path" in query:
            excluded = set(kwargs.get("excluded", []))
            assert "AWARDED" not in excluded
            assert "AWARDED_TO" not in excluded
            # retired summary layer: leftovers must never leak through
            assert "CLIENT_OF" in excluded
            assert "SUPPLIER_OF" in excluded
            assert "REPORTED" in excluded
            assert "SAME_AS" in excluded
            return FakeResult([])
        return FakeResult(None)

    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/comp-aaa?depth=1")
    cleanup_dishka()
    assert resp.status_code == 200


# ── Regression: Neo4j temporal types must be ISO-serialized ────
# The authority multilingual backfill writes `multilingual_updated_at:
# datetime()` on every enriched Authority. Before the fix, the graph
# endpoint returned those nodes verbatim — FastAPI choked on the
# neo4j.time.DateTime instance and 500'd. The prod smoke suite caught
# this via BROWSE-08 on Siemens AG (who is linked to dozens of
# enriched authorities). Duck-typed: anything with isoformat() works,
# covering both neo4j.time.DateTime and stdlib datetime.

def test_node_with_datetime_property_serializes_as_iso():
    """A node whose properties contain a datetime-like value must be
    returned as an ISO string, not a raw object (which would 500)."""
    auth_with_dt = FakeNode(
        labels=["Authority"],
        props={
            "authority_id": "auth-dt",
            "name": "Ville de Paris",
            "country": "FRA",
            # This is the property that used to break the response.
            "multilingual_updated_at": datetime(
                2026, 4, 22, 12, 0, 0, tzinfo=timezone.utc,
            ),
        },
        element_id="auth-dt-elem",
    )
    center = FakeNode(
        labels=["Company"],
        props={"gmr_id": "comp-with-auth", "name": "Acme"},
        element_id="acme-elem",
    )
    # Direct edge from center to the Authority with a DateTime prop.
    rel = FakeRelationship(
        start=auth_with_dt, end=center, rel_type="AWARDED_TO",
        props={"detected_at": datetime(2026, 1, 1, tzinfo=timezone.utc)},
    )
    path = FakePath([center, auth_with_dt], [rel])

    def handler(query, **kwargs):
        if "labels(n)[0]" in query:
            return FakeResult({"label": "Company"})
        if "RETURN n LIMIT 1" in query:
            return FakeResult({"n": center})
        if "RETURN path" in query:
            return FakeResult([{"path": path}])
        return FakeResult(None)

    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    resp = client.get("/graph/comp-with-auth?depth=1")
    cleanup_dishka()
    assert resp.status_code == 200, resp.text

    body = resp.json()
    # Authority node made it into the response
    auth_nodes = [n for n in body["nodes"] if n["type"] == "Authority"]
    assert len(auth_nodes) == 1
    dt_value = auth_nodes[0]["properties"]["multilingual_updated_at"]
    # ISO-8601 string, not a dict / object / timestamp integer
    assert isinstance(dt_value, str)
    assert dt_value.startswith("2026-04-22T12:00:00")

    # Edge properties get the same treatment
    assert len(body["edges"]) == 1
    edge_dt = body["edges"][0]["properties"]["detected_at"]
    assert isinstance(edge_dt, str)
    assert edge_dt.startswith("2026-01-01T")


# ── GE-API-11: identity classes collapse onto the center ──────
#
# eu-LISA on shared is two Authority nodes the consolidator approved as
# the same buyer, with three contracts on one and one on the other. The
# contracts list resolves identity and counted 4; the explorer traversed
# from the single node it was handed and drew 3. These pin the fix:
# resolve the class first, then render it as one entity.

COMPANY_A_TWIN = FakeNode(
    ["Company"], {"gmr_id": "comp-twin", "name": "Acme Corporation", "country": "FRA"},
)
CONTRACT_TWIN = FakeNode(["Contract"], {
    "ted_notice_id": "con-twin", "title": "Twin's contract", "value_eur": 900,
})
REL_TWIN_AWARDED_TO = FakeRelationship(CONTRACT_TWIN, COMPANY_A_TWIN, "AWARDED_TO")
REL_SAME_AS = FakeRelationship(COMPANY_A, COMPANY_A_TWIN, "SAME_AS",
                               {"confidence": 0.97, "method": "lei_match"})


def _class_handler(class_ids, paths):
    """Neo4j stub: comp-aaa is a Company, its identity class is
    `class_ids`, and the traversal returns `paths`."""
    def handler(query, **kwargs):
        if "labels(n)[0]" in query:
            return FakeResult({"label": "Company"}
                              if kwargs.get("eid") == "comp-aaa" else None)
        if "RETURN n LIMIT 1" in query:
            return FakeResult({"n": COMPANY_A})
        if "apoc.path.subgraphNodes" in query:
            return FakeResult([{"id": i} for i in class_ids])
        if "MATCH path" in query:
            return FakeResult([{"path": p} for p in paths])
        return FakeResult(None)
    return handler


def test_traversal_anchors_on_the_whole_identity_class():
    """The seed's id alone is not the anchor — every member's is, or a
    contract awarded to the twin is unreachable."""
    seen = {}

    def handler(query, **kwargs):
        if "MATCH path" in query:
            seen["ids"] = kwargs.get("ids")
            seen["query"] = query
            return FakeResult([])
        return _class_handler(["comp-aaa", "comp-twin"], [])(query, **kwargs)

    client = make_test_client(neo4j_client=FakeNeo4jClient(handler))
    try:
        assert client.get("/api/graph/comp-aaa?depth=1").status_code == 200
    finally:
        cleanup_dishka()
    assert seen["ids"] == ["comp-aaa", "comp-twin"]
    assert "IN $ids" in seen["query"]


def test_the_twins_contract_is_reachable_from_the_seed():
    """The eu-LISA case: a contract hanging off the OTHER record in the
    class must appear, or the explorer keeps disagreeing with the
    contracts list."""
    path = FakePath([CONTRACT_TWIN, COMPANY_A_TWIN], [REL_TWIN_AWARDED_TO])
    client = make_test_client(neo4j_client=FakeNeo4jClient(
        _class_handler(["comp-aaa", "comp-twin"], [path])))
    try:
        body = client.get("/api/graph/comp-aaa?depth=1").json()
    finally:
        cleanup_dishka()
    assert "con-twin" in {n["id"] for n in body["nodes"]}


def test_the_twin_renders_as_the_center_not_as_a_second_node():
    """One entity, one node. Leaving the duplicate in place is what the
    identity model exists to prevent, and the UI would draw two circles
    for one company."""
    path = FakePath([CONTRACT_TWIN, COMPANY_A_TWIN], [REL_TWIN_AWARDED_TO])
    client = make_test_client(neo4j_client=FakeNeo4jClient(
        _class_handler(["comp-aaa", "comp-twin"], [path])))
    try:
        body = client.get("/api/graph/comp-aaa?depth=1").json()
    finally:
        cleanup_dishka()
    ids = {n["id"] for n in body["nodes"]}
    assert "comp-twin" not in ids
    assert "comp-aaa" in ids
    # and the twin's edge now points at the center
    awarded = [e for e in body["edges"] if e["type"] == "AWARDED_TO"]
    assert awarded
    assert all(e["target"] == "comp-aaa" for e in awarded)


def test_member_to_member_edges_are_not_drawn():
    """After the collapse a SAME_AS between two members is a self-loop
    on the center, which says nothing about the entity."""
    path = FakePath([COMPANY_A, COMPANY_A_TWIN], [REL_SAME_AS])
    client = make_test_client(neo4j_client=FakeNeo4jClient(
        _class_handler(["comp-aaa", "comp-twin"], [path])))
    try:
        body = client.get("/api/graph/comp-aaa?depth=1").json()
    finally:
        cleanup_dishka()
    assert body["edges"] == []
    assert not any(e["source"] == e["target"] for e in body["edges"])


def test_one_contract_awarded_to_two_members_is_one_edge():
    """Both members' AWARDED_TO edges collapse to the same endpoints, so
    the dedup has to run AFTER the remap or the UI draws it twice."""
    rel_a = FakeRelationship(CONTRACT_1, COMPANY_A, "AWARDED_TO")
    rel_b = FakeRelationship(CONTRACT_1, COMPANY_A_TWIN, "AWARDED_TO")
    paths = [FakePath([CONTRACT_1, COMPANY_A], [rel_a]),
             FakePath([CONTRACT_1, COMPANY_A_TWIN], [rel_b])]
    client = make_test_client(neo4j_client=FakeNeo4jClient(
        _class_handler(["comp-aaa", "comp-twin"], paths)))
    try:
        body = client.get("/api/graph/comp-aaa?depth=1").json()
    finally:
        cleanup_dishka()
    assert len([e for e in body["edges"] if e["type"] == "AWARDED_TO"]) == 1


def test_an_unmerged_entity_is_unaffected():
    """The overwhelmingly common case: a class of one behaves exactly as
    before, with no extra nodes dropped and no edges rewritten."""
    path = FakePath([CONTRACT_1, COMPANY_A], [REL_AWARDED_TO])
    client = make_test_client(neo4j_client=FakeNeo4jClient(
        _class_handler(["comp-aaa"], [path])))
    try:
        body = client.get("/api/graph/comp-aaa?depth=1").json()
    finally:
        cleanup_dishka()
    assert {n["id"] for n in body["nodes"]} == {"comp-aaa", "con-111"}
    assert len(body["edges"]) == 1


def test_the_seed_survives_a_class_query_that_returns_nothing():
    """Defence in depth: if the BFS comes back empty (no :SAME_AS rows,
    a stubbed store, a null key on a member) the caller must still get
    its own entity rather than an empty anchor list matching nothing."""
    path = FakePath([CONTRACT_1, COMPANY_A], [REL_AWARDED_TO])
    client = make_test_client(neo4j_client=FakeNeo4jClient(
        _class_handler([], [path])))
    try:
        body = client.get("/api/graph/comp-aaa?depth=1").json()
    finally:
        cleanup_dishka()
    assert body["center"]["id"] == "comp-aaa"
    assert "comp-aaa" in {n["id"] for n in body["nodes"]}
