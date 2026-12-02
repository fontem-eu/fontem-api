"""The graph view identifies a national register's contract (Portugal's BASE),
which has no TED notice id, by its contract_key."""


def test_a_register_contract_is_identified_by_its_contract_key():
    from src.api.routers.graph import _node_id  # pylint: disable=import-outside-toplevel

    class _Node(dict):
        element_id = "4:abc:1"

    assert _node_id(_Node(contract_key="base-pt:11486932", source="base-pt")) == "base-pt:11486932"
