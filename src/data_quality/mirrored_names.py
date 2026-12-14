"""Is what search reads from Virtuoso, by way of the graph, what Virtuoso says?

Names only Virtuoso holds are copied onto the graph's nodes
(src/etl/mirror_names.py) and searched there. A copy can be wrong in ways
nothing else notices — a search that finds less looks like a search with
less to find — so the catalogue asks, for legal acts and Wikidata items each:

* was every node read, and lately (two queries in the catalogue);
* does nearly every one that was read have a name: on 2026-12-14 a quarter of
  the items had none, because the loader did not ask for the language code
  "mul", under which Wikidata keeps a name that is the same in every language;
* does a random sample have, language by language, exactly the names the
  mirror has now (``sample_agrees``): missing, extra and different all count;
* does each full-text index exist, is it online and does it cover every
  property the engine asks it for (``search_indexes``).
"""
from __future__ import annotations

from typing import Any, Callable, Mapping

from src.etl.mirror_names import Names, endpoints, plain
from src.search.graph import expected_indexes

#: Nodes compared a run: at most 25 names each.
SAMPLE = 300
_BATCH = 100
_EXAMPLES = 3


def _sample_query(kind: Names) -> str:
    return (
        f"MATCH (n:{kind.label}) WHERE n.names_read_at IS NOT NULL\n"
        f"WITH n, rand() AS chance ORDER BY chance LIMIT {SAMPLE}\n"
        f"RETURN n.{kind.key} AS key, "
        f"n{{{', '.join('.' + p for p in kind.properties)}}} AS names")


def differences(kind: Names, ours: Mapping[str, Any],
                theirs: Mapping[str, list[str]]) -> list[str]:
    """The properties in which a node's names are not the mirror's."""
    return [prop for prop in kind.properties
            if (plain(ours.get(prop)) or None) not in (theirs.get(prop) or [None])]


def sample_agrees(client, timed: Callable[[str], Any], kind: Names,
                  endpoint: str | None = None) -> dict:
    """Compare a random sample with the mirror, name by name."""
    endpoint = endpoint or endpoints()[kind.what]
    if not endpoint:
        raise RuntimeError(f"no mirror is configured for {kind.what}")
    with client.session() as session:
        rows = session.run(timed(_sample_query(kind))).data()
    total, wrong = 0, []
    for start in range(0, len(rows), _BATCH):
        batch = rows[start:start + _BATCH]
        mirror = kind.read(endpoint, [r["key"] for r in batch])
        for row in batch:
            theirs = mirror.get(row["key"]) or {}
            total += len({*theirs, *(p for p, v in row["names"].items() if v)})
            wrong += [f"{row['key']} {prop}" for prop in differences(kind, row["names"], theirs)]
    return {"total": total, "hits": len(wrong), "detail": ", ".join(wrong[:_EXAMPLES])}


def search_indexes(client, timed: Callable[[str], Any]) -> dict:
    """The search's full-text indexes that are missing, not online, or without
    a property the engine asks them for."""
    with client.session() as session:
        found = {r["name"]: r for r in session.run(timed(
            "SHOW FULLTEXT INDEXES YIELD name, state, properties "
            "RETURN name, state, properties")).data()}
    wrong = []
    for name, properties in expected_indexes().items():
        index = found.get(name)
        if index is None:
            wrong.append(f"{name} is missing")
        elif index["state"] != "ONLINE":
            wrong.append(f"{name} is {index['state']}")
        elif lacking := properties - set(index["properties"]):
            wrong.append(f"{name} lacks {', '.join(sorted(lacking))}")
    return {"violations": len(wrong), "total": len(expected_indexes()),
            "detail": "; ".join(wrong[:_EXAMPLES])}
