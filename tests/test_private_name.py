"""A natural-person supplier (Portugal's BASE): the neutral label in `name`
is all that leaves the graph; the person's name, in private_name, never does
-- not through the Data Studio's Cypher proxy, not through the graph view."""
# pylint: disable=import-outside-toplevel

from tests.dishka_fixtures import cleanup_dishka
from tests.test_api_query import _client


def test_a_natural_persons_name_never_leaves_the_graph_view():
    """BASE suppliers who are people carry a neutral label as `name`; the
    person's name is in private_name and must not reach the explorer."""
    from src.api.routers.graph import _clean_props  # pylint: disable=import-outside-toplevel
    props = _clean_props({"gmr_id": "p-1", "name": "Pessoa singular",
                          "entity_kind": "NATURAL_PERSON", "private_name": "Filomena Ferreira"})
    assert props == {"name": "Pessoa singular", "entity_kind": "NATURAL_PERSON"}


def test_a_register_contract_is_identified_by_its_contract_key():
    from src.api.routers.graph import _node_id  # pylint: disable=import-outside-toplevel

    class _Node(dict):
        element_id = "4:abc:1"

    assert _node_id(_Node(contract_key="base-pt:11486932", source="base-pt")) == "base-pt:11486932"


def test_a_persons_name_is_neither_queryable_nor_returned():
    """BASE natural-person suppliers keep their name in private_name, never
    shown: a query naming it is refused, and a map that carries it (c {.*},
    properties(c)) comes back without it."""
    c = _client(cols=("c",), records=[{"c": {"name": "Pessoa singular",
                                             "private_name": "Filomena Ferreira"}}])
    try:
        r = c.post("/query/cypher", json={"query": "MATCH (c:Company) RETURN c.private_name"})
        assert r.status_code == 400 and "private_name" in r.text
        r = c.post("/query/cypher", json={"query": "MATCH (c:Company) RETURN c {.*} AS c"})
        assert r.status_code == 200, r.text
        assert r.json()["rows"] == [[{"name": "Pessoa singular"}]]
    finally:
        cleanup_dishka()
