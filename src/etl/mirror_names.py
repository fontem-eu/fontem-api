"""Give the graph's nodes the names only Virtuoso knows them by.

Search asks the graph (src/search/graph.py). Two kinds of node carry little
of what they are called:

* **:LegalAct** has its English and French titles
  (materialize_legal_acts.py); the CELLAR mirror has one in each language the
  act was published in, up to 24. Written here as ``title_<lang>``.
* **:WikidataItem** has a QID and nothing else. The Wikidata mirror has the
  names the entity goes by in each language. Written as ``label_<lang>``.

They are copied rather than asked for while a reader waits. Virtuoso's own
text index answers a word it has in memory in 50 ms, one it has to read from
disk in 1 to 3.5 s, and the beginning of a common word in 11 s (prod,
2026-12-14); on the nodes they cost the search nothing it was not paying.

What keeps the copies honest is in the data-quality catalogue
(src/data_quality/mirrored_names.py): that every node was read, lately, has a
name, and has the name the mirror has.

Incremental: a node is read once (``names_read_at``) and again after
REFRESH_DAYS, at most ``--limit`` nodes a run, so after the first pass a run
is the day's new nodes and a slice of the old. Small batches with a pause:
the mirror is prod Virtuoso, and large joins have brought it down before.

    python -m src.etl.mirror_names                 # both
    python -m src.etl.mirror_names --only acts
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from dataclasses import dataclass
from typing import Callable

import httpx
from neo4j import GraphDatabase

from src.data.sparql import wikidata_mirror as wm
from src.etl.legislative.materialize_legal_acts import MIRROR_GRAPH, sparql
from src.search.graph import LANGUAGES

logger = logging.getLogger(__name__)

BATCH = 200
PAUSE_S = 0.5
REFRESH_DAYS = 120
#: Batches in a row the mirror may fail before the run gives up.
GIVE_UP = 5

LAST_SUMMARY: str | None = None

#: The Publications Office's language codes, in the order of LANGUAGES.
_OFFICE_CODES = ("BUL CES DAN DEU ELL ENG SPA EST FIN FRA GLE HRV HUN ITA LIT LAV MLT NLD POL"
                 " POR RON SLK SLV SWE").split()
_LANGUAGE = dict(zip(_OFFICE_CODES, LANGUAGES))

#: Wikidata's "the same in every language": all the name a quarter of the items
#: have, the newer ones (2026-12-14).
EVERY_LANGUAGE = "mul"

#: What a mirror calls a node: property -> its names, the one to store first.
#: More than one where the mirror holds several for a language.
NamesOf = dict[str, list[str]]

#: Typed values: Virtuoso matches a plain literal against none of them.
_TITLES = """
PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
SELECT DISTINCT (STR(?cx) AS ?celex) ?lang (STR(?t) AS ?title)
WHERE {{ GRAPH <{graph}> {{
  VALUES ?cx {{ {values} }}
  ?w cdm:resource_legal_id_celex ?cx .
  ?e cdm:expression_belongs_to_work ?w .
  ?e cdm:expression_uses_language ?lang .
  ?e cdm:expression_title ?t .
}} }}
"""


def act_titles(endpoint: str, celexes: list[str]) -> dict[str, NamesOf]:
    """CELEX -> ``title_<lang>`` -> its titles, for every language of the site."""
    found: dict[str, dict[str, set[str]]] = {}
    values = " ".join(f'"{c}"^^xsd:string' for c in celexes)
    for row in sparql(endpoint, _TITLES.format(graph=MIRROR_GRAPH, values=values)):
        lang = _LANGUAGE.get(row["lang"].rsplit("/", 1)[-1])
        title = plain(row.get("title"))
        if lang and title:
            found.setdefault(row["celex"], {}).setdefault(f"title_{lang}", set()).add(title)
    # In one order, so a rerun stores what the last run did.
    return {celex: {prop: sorted(titles) for prop, titles in names.items()}
            for celex, names in found.items()}


def plain(text: str | None) -> str:
    """``text`` on one line, as the loader stores it."""
    return " ".join((text or "").split())


def _labels_query(qids: list[str]) -> str:
    values = " ".join(f"<{wm.WD}{q}>" for q in qids)
    langs = ", ".join(f'"{lang}"' for lang in (*LANGUAGES, EVERY_LANGUAGE))
    return (
        f"SELECT ?item ?label ?g WHERE {{ VALUES ?g {{ <{wm.LIVE_GRAPH}> <{wm.BULK_GRAPH}> }} "
        f"VALUES ?item {{ {values} }} "
        f"GRAPH ?g {{ ?item <{wm.LABEL}> ?label }} FILTER(lang(?label) IN ({langs})) }}")


def item_labels(endpoint: str, qids: list[str]) -> dict[str, NamesOf]:
    """QID -> ``label_<lang>`` -> its label; the live graph's where both have one."""
    reply = httpx.post(endpoint, data={"query": _labels_query(qids)}, timeout=60,
                       headers={"Accept": "application/sparql-results+json"})
    reply.raise_for_status()
    out: dict[str, NamesOf] = {}
    for row in reply.json()["results"]["bindings"]:
        names = out.setdefault(row["item"]["value"][len(wm.WD):], {})
        prop = f"label_{row['label'].get('xml:lang', '')}"
        if row["g"]["value"] == wm.LIVE_GRAPH or prop not in names:
            names[prop] = [plain(row["label"]["value"])]
    return out


@dataclass(frozen=True)
class Names:
    """One kind of node and where its names are read."""
    what: str
    label: str
    key: str
    #: Every property a name is stored in.
    properties: tuple[str, ...]
    read: Callable[[str, list[str]], dict[str, NamesOf]]


ACTS = Names("acts", "LegalAct", "celex", tuple(f"title_{x}" for x in LANGUAGES), act_titles)
ITEMS = Names("items", "WikidataItem", "qid",
              tuple(f"label_{x}" for x in (*LANGUAGES, EVERY_LANGUAGE)), item_labels)
KINDS = (ACTS, ITEMS)


def stored(kind: Names, names: NamesOf | None) -> dict[str, str | None]:
    """What to write on a node: each name, and null where the mirror has none
    any more, so a title it took back goes. Nothing at all for a node it has
    no name for: that is as likely a mirror half loaded as a name withdrawn."""
    if not names:
        return {}
    return {prop: (names.get(prop) or [None])[0] for prop in kind.properties}


def endpoints() -> dict[str, str | None]:
    """Where each kind's mirror answers, from the environment."""
    return {ACTS.what: os.environ.get("VIRTUOSO_SPARQL_URL"),
            ITEMS.what: os.environ.get("WIKIDATA_SPARQL_URL") or wm.DEFAULT_URL}


def pending(kind: Names) -> str:
    """The next batch after ``$after`` that has never been read, or not lately."""
    return (
        f"MATCH (n:{kind.label}) WHERE n.{kind.key} > $after\n"
        "  AND (n.names_read_at IS NULL"
        " OR n.names_read_at < datetime() - duration({days: $refresh}))\n"
        f"RETURN n.{kind.key} AS key ORDER BY n.{kind.key} LIMIT $batch")


def store(kind: Names) -> str:
    """Write a batch: every node asked about is marked read, named or not."""
    return (f"UNWIND $rows AS row MATCH (n:{kind.label} {{{kind.key}: row.key}})\n"
            "SET n += row.names, n.names_read_at = datetime()")


def copy_names(driver, endpoint: str, kind: Names, limit: int, pause: float = PAUSE_S) -> dict:
    """Read and write up to ``limit`` nodes' names."""
    counts = {"read": 0, "named": 0, "failed": 0}
    after, failures = "", 0
    while counts["read"] < limit:
        with driver.session() as session:
            keys = [r["key"] for r in session.run(
                pending(kind), after=after, refresh=REFRESH_DAYS, batch=BATCH).data()]
        if not keys:
            break
        after = keys[-1]
        try:
            names = kind.read(endpoint, keys)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            failures += 1
            counts["failed"] += len(keys)
            logger.warning("%s: the mirror did not answer (%d in a row): %s",
                           kind.what, failures, exc)
            if failures >= GIVE_UP:
                raise
            time.sleep(pause * 20)
            continue
        failures = 0
        with driver.session() as session:
            session.run(store(kind), rows=[{"key": k, "names": stored(kind, names.get(k))}
                                           for k in keys]).consume()
        counts["read"] += len(keys)
        counts["named"] += sum(1 for k in keys if names.get(k))
        if counts["read"] % (BATCH * 25) == 0:
            logger.info("%s: %s", kind.what, counts)
        time.sleep(pause)
    return counts


def main(argv: list[str] | None = None) -> int:
    """Copy both kinds' names; non-zero when a mirror gave out."""
    global LAST_SUMMARY  # pylint: disable=global-statement
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", choices=[k.what for k in KINDS])
    parser.add_argument("--limit", type=int, default=20_000, help="nodes of each kind a run")
    args = parser.parse_args(argv)
    driver = GraphDatabase.driver(os.environ["NEO4J_URI"], auth=(
        os.environ.get("NEO4J_USER", "neo4j"), os.environ["NEO4J_PASSWORD"]))
    summary, failed = [], False
    with driver:
        for kind in KINDS:
            if args.only and kind.what != args.only:
                continue
            endpoint = endpoints()[kind.what]
            if not endpoint:
                summary.append(f"{kind.what}: no mirror configured")
                continue
            # One mirror down is no reason to skip the other.
            try:
                counts = copy_names(driver, endpoint, kind, args.limit)
            except (httpx.HTTPError, ValueError, KeyError):
                logger.exception("%s: gave up", kind.what)
                summary.append(f"{kind.what}: gave up")
                failed = True
                continue
            summary.append(f"{kind.what}: {counts['read']} read, {counts['named']} named")
            failed = failed or counts["failed"] > 0
    LAST_SUMMARY = "; ".join(summary)
    logger.info("%s", LAST_SUMMARY)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
