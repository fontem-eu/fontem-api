"""Put politicians, legal acts and Wikidata items in search.

The embedding sink indexes what arrives as events. Legal acts
(src/etl/legislative/materialize_legal_acts.py) and Wikidata items (the
consolidator's HAS_WIKI links) are written straight into the graph, so they
never reached search: 231,886 acts and 161,329 items on prod, none findable.
This job indexes them, nightly, before the rank job (etl-search-rank):

* **politician** (id: the European Parliament's person number): the name,
  with the party, the political group and the country, which the card shows.
  They arrive as events the embedding sink does not know. First, because it
  is the smallest pass and needs nothing outside the cluster.
* **legislation** (id: CELEX): the act's English title, or its French one
  where it has no English; the other as an extra name, so a French reader
  finds it in French. Linked out to EUR-Lex.
* **wikidata** (id: QID): the item's labels in the 24 EU languages and its
  English description, from the Wikidata mirror, so an entity is found by
  the names it is known by (Deutsche Bahn, not DB Fernverkehr AG). The rank
  job puts an item in the cluster of the one entity it describes, so the two
  are one search result.

Rows go into search.entity_embeddings, embedded with the model every other
row uses (linguistics /embed_batch); the thin table's trigger and the rank
job do the rest. Incremental: a row is embedded only when its text changed,
rewritten when its details did, and deleted when its node is gone — the
deletion only after a complete pass, so a mirror outage halfway never empties
the index.

The mirror is prod Virtuoso, which has fallen over under heavy queries
before: labels are read MIRROR_BATCH items at a time, with a pause between.

Usage:
    python -m src.etl.search_graph_index                    # both
    python -m src.etl.search_graph_index --only legislation
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

import psycopg
from neo4j import GraphDatabase, READ_ACCESS

from src.data.linguistics.client import LinguisticsClient
from src.data.sparql import wikidata_mirror as wm

logger = logging.getLogger(__name__)

LAST_SUMMARY: str | None = None

#: The languages the site speaks: the labels an item is found by.
LANGUAGES = ("bg", "cs", "da", "de", "el", "en", "es", "et", "fi", "fr", "ga", "hr", "hu",
             "it", "lt", "lv", "mt", "nl", "pl", "pt", "ro", "sk", "sl", "sv")
GRAPH_PAGE = 2000
EMBED_BATCH = 64
MIRROR_BATCH = 200
MIRROR_PAUSE_S = 0.5
#: Consecutive mirror failures after which the Wikidata pass gives up.
MIRROR_GIVE_UP = 5
#: Entities an item card names (most items describe one).
MAX_LINKS = 5
EURLEX = "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:{celex}"


@dataclass
class Row:  # pylint: disable=too-many-instance-attributes
    """One search row, as the sink writes them."""
    entity_type: str
    entity_id: str
    embed_text: str
    name: str
    other_names: str = ""
    country: str | None = None
    event_date: str | None = None
    sector: str | None = None
    meta: dict = field(default_factory=dict)


# ── Legal acts ─────────────────────────────────────────────────────────

_ACTS = """
MATCH (a:LegalAct) WHERE a.celex > $after
WITH a ORDER BY a.celex LIMIT $page
RETURN a.celex AS celex, a.title_en AS title_en, a.title_fr AS title_fr,
       a.doc_type AS doc_type, a.date_document AS date, a.in_force AS in_force,
       a.eli AS eli
"""


def act_row(rec: dict) -> Row | None:
    """A legal act as a search row; None for one with no title at all."""
    title = rec.get("title_en") or rec.get("title_fr")
    if not title:
        return None
    celex = rec["celex"]
    kind = rec.get("doc_type") or "Legal act"
    date = rec.get("date") or None
    return Row(
        entity_type="legislation", entity_id=celex,
        # "<title> — <kind, date>", the shape the router splits into a card.
        embed_text=f"{title} — {kind}{', ' + date if date else ''} — CELEX {celex}",
        name=title,
        other_names=rec.get("title_fr") if rec.get("title_en") else "",
        event_date=date, sector=kind,
        meta={"celex": celex, "eli": rec.get("eli"), "doc_type": kind,
              "in_force": rec.get("in_force") == "true",
              "title_en": rec.get("title_en"), "title_fr": rec.get("title_fr"),
              "eurlex_url": EURLEX.format(celex=celex)},
    )


# ── Politicians ────────────────────────────────────────────────────────

_POLITICIANS = """
MATCH (p:Politician) WHERE p.person_id > $after AND p._stub IS NULL
WITH p ORDER BY p.person_id LIMIT $page
RETURN p.person_id AS person_id, p.name AS name, p.country AS country,
       p.group AS `group`, p.group_name AS group_name, p.party AS party,
       p.party_name AS party_name, p.role AS role, p.is_member AS is_member,
       p.is_member AND last(p.mandate_ends) = '' AS in_office
"""


def politician_row(rec: dict) -> Row | None:
    """A politician as a search row; None for one without a name."""
    if not rec.get("name"):
        return None
    meta = {k: rec.get(k) for k in ("group", "group_name", "party", "party_name", "role",
                                    "is_member", "in_office") if rec.get(k) is not None}
    known_as = " · ".join(filter(None, (
        rec.get("party_name") or rec.get("party") or rec.get("role"), rec.get("group"))))
    return Row(
        entity_type="politician", entity_id=rec["person_id"],
        embed_text=f"{rec['name']} — {known_as}" if known_as else rec["name"],
        name=rec["name"], country=rec.get("country"), meta=meta)


# ── Wikidata items ─────────────────────────────────────────────────────

_ITEMS = """
MATCH (w:WikidataItem) WHERE w.qid > $after
WITH w ORDER BY w.qid LIMIT $page
RETURN w.qid AS qid,
       [(w)<-[:HAS_WIKI]-(m) | {
          type: CASE WHEN m:Company THEN 'company' WHEN m:Authority THEN 'authority'
                     WHEN m:InvestmentFund THEN 'fund'
                     WHEN m:Disclosure AND m.system = 'eu-lobbying' THEN 'eu_lobbying' END,
          id: coalesce(m.gmr_id, m.authority_id, m.disclosure_id),
          name: coalesce(m.name, m.title, m.detail_name),
          country: m.country}] AS linked
"""


def _labels_query(qids: list[str]) -> str:
    values = " ".join(f"<{wm.WD}{q}>" for q in qids)
    graphs = f"<{wm.LIVE_GRAPH}> <{wm.BULK_GRAPH}>"
    langs = ", ".join(f'"{lang}"' for lang in LANGUAGES)
    return (
        f"SELECT ?item ?label ?description WHERE {{ VALUES ?g {{ {graphs} }} "
        f"VALUES ?item {{ {values} }} "
        f"{{ GRAPH ?g {{ ?item <{wm.LABEL}> ?label }} FILTER(lang(?label) IN ({langs})) }} "
        f"UNION {{ GRAPH ?g {{ ?item <{wm.DESCRIPTION}> ?description }} "
        f"FILTER(lang(?description) = \"en\") }} }}"
    )


def mirror_labels(mirror: wm.WikidataMirror, qids: list[str]) -> dict[str, dict]:
    """``qid -> {"labels": {lang: label}, "description": str|None}``."""
    out: dict[str, dict] = {q: {"labels": {}, "description": None} for q in qids}
    for row in mirror._select(_labels_query(qids)):  # pylint: disable=protected-access
        qid = row["item"]["value"][len(wm.WD):]
        entry = out.get(qid)
        if entry is None:
            continue
        if "label" in row:
            entry["labels"].setdefault(row["label"].get("xml:lang", ""), row["label"]["value"])
        if "description" in row and not entry["description"]:
            entry["description"] = row["description"]["value"]
    return out


def item_row(qid: str, linked: list[dict], found: dict) -> Row | None:
    """A Wikidata item as a search row; None for one with no label."""
    labels = found.get("labels") or {}
    name = labels.get("en") or next(iter(labels.values()), None)
    if not name:
        return None
    description = found.get("description")
    links = [link for link in linked if link.get("type") and link.get("id")][:MAX_LINKS]
    others = sorted({label for label in labels.values() if label != name})
    return Row(
        entity_type="wikidata", entity_id=qid,
        embed_text=f"{name} — {description}" if description else name,
        name=name, other_names=" ".join(others),
        country=next((link["country"] for link in links if link.get("country")), None),
        meta={"qid": qid, "url": f"https://www.wikidata.org/wiki/{qid}", "label": name,
              "description": description, "links": links},
    )


# ── Writing ────────────────────────────────────────────────────────────

_EXISTING = """
SELECT entity_id, embed_text, meta, country FROM search.entity_embeddings
 WHERE entity_type = %s AND entity_id = ANY(%s)
"""

_UPSERT = """
INSERT INTO search.entity_embeddings
  (entity_type, entity_id, encoder_id, embed_text, embedding, name_lex, name_lex_i18n,
   country, event_date, nuts, sector, meta, last_seq)
VALUES (%s, %s, %s, %s, %s::vector, to_tsvector('simple', %s), to_tsvector('simple', %s),
        %s, %s, NULL, %s, %s, 0)
ON CONFLICT (entity_type, entity_id) DO UPDATE SET
  encoder_id = EXCLUDED.encoder_id, embed_text = EXCLUDED.embed_text,
  embedding = EXCLUDED.embedding, name_lex = EXCLUDED.name_lex,
  name_lex_i18n = EXCLUDED.name_lex_i18n, country = EXCLUDED.country,
  event_date = EXCLUDED.event_date, sector = EXCLUDED.sector, meta = EXCLUDED.meta,
  updated_at = now()
"""

_UPDATE_DETAILS = """
UPDATE search.entity_embeddings SET meta = %s, country = %s, updated_at = now()
 WHERE entity_type = %s AND entity_id = %s
"""


def _vec(values: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in values) + "]"


@dataclass
class Counts:
    seen: int = 0
    embedded: int = 0
    updated: int = 0
    deleted: int = 0
    skipped: int = 0


def write(conn: psycopg.Connection, rows: list[Row],
          embed: Callable[[list[str]], list[tuple[list[float], str]]],
          counts: Counts) -> None:
    """Write a page: embed what is new or changed, update what only moved."""
    if not rows:
        return
    etype = rows[0].entity_type
    with conn.cursor() as cur:
        cur.execute(_EXISTING, (etype, [r.entity_id for r in rows]))
        stored = {eid: (text, meta, country) for eid, text, meta, country in cur.fetchall()}
    fresh = [r for r in rows if stored.get(r.entity_id, (None,))[0] != r.embed_text]
    fresh_ids = {r.entity_id for r in fresh}
    moved = [r for r in rows if r.entity_id in stored and r.entity_id not in fresh_ids
             and (stored[r.entity_id][1], stored[r.entity_id][2]) != (r.meta, r.country)]
    with conn.cursor() as cur:
        for start in range(0, len(fresh), EMBED_BATCH):
            chunk = fresh[start:start + EMBED_BATCH]
            vectors = embed([r.embed_text for r in chunk])
            cur.executemany(_UPSERT, [
                (r.entity_type, r.entity_id, encoder, r.embed_text, _vec(vector), r.name,
                 r.other_names, r.country, r.event_date, r.sector, json.dumps(r.meta))
                for r, (vector, encoder) in zip(chunk, vectors)])
        if moved:
            cur.executemany(_UPDATE_DETAILS, [
                (json.dumps(r.meta), r.country, r.entity_type, r.entity_id) for r in moved])
    conn.commit()
    counts.embedded += len(fresh)
    counts.updated += len(moved)


def delete_missing(conn: psycopg.Connection, etype: str, seen: set[str]) -> int:
    """Delete this type's rows whose node is gone. Only after a full pass."""
    with conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE seen_ids (entity_id text PRIMARY KEY) ON COMMIT DROP")
        with cur.copy("COPY seen_ids (entity_id) FROM STDIN") as cp:
            for eid in seen:
                cp.write_row((eid,))
        cur.execute(
            "DELETE FROM search.entity_embeddings e WHERE e.entity_type = %s"
            " AND NOT EXISTS (SELECT 1 FROM seen_ids s WHERE s.entity_id = e.entity_id)",
            (etype,))
        gone = cur.rowcount or 0
    conn.commit()
    return gone


# ── Passes ─────────────────────────────────────────────────────────────

def _graph_pages(driver, query: str, key: str, page: int) -> Iterator[list[dict]]:
    after = ""
    while True:
        with driver.session(default_access_mode=READ_ACCESS) as session:
            records = [r.data() for r in session.run(query, after=after, page=page)]
        if not records:
            return
        yield records
        after = records[-1][key]
        if len(records) < page:
            return


# The graph, the store, the embedder, and what to read and how.
# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _node_pass(driver, conn, embed, query: str, key: str, to_row, etype: str,
               page: int) -> Counts:
    """Index every node a query pages through, one row each."""
    counts, seen = Counts(), set()
    for records in _graph_pages(driver, query, key, page):
        rows = [row for row in map(to_row, records) if row]
        counts.skipped += len(records) - len(rows)
        seen.update(r.entity_id for r in rows)
        counts.seen += len(rows)
        write(conn, rows, embed, counts)
    counts.deleted = delete_missing(conn, etype, seen)
    return counts


def legislation_pass(driver, conn, embed, page: int = GRAPH_PAGE) -> Counts:
    """Every legal act."""
    return _node_pass(driver, conn, embed, _ACTS, "celex", act_row, "legislation", page)


def politician_pass(driver, conn, embed, page: int = GRAPH_PAGE) -> Counts:
    """Every politician."""
    return _node_pass(driver, conn, embed, _POLITICIANS, "person_id", politician_row,
                      "politician", page)


# The graph, the store, the embedder and the mirror, and two knobs for tests.
# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def wikidata_pass(driver, conn, embed, mirror: wm.WikidataMirror,
                  page: int = GRAPH_PAGE, pause: float = MIRROR_PAUSE_S) -> Counts:
    counts, seen, failures = Counts(), set(), 0
    for records in _graph_pages(driver, _ITEMS, "qid", page):
        for start in range(0, len(records), MIRROR_BATCH):
            batch = records[start:start + MIRROR_BATCH]
            try:
                found = mirror_labels(mirror, [r["qid"] for r in batch])
                failures = 0
            except wm.MirrorUnavailable as exc:
                failures += 1
                logger.warning("wikidata: mirror unavailable (%d in a row): %s", failures, exc)
                if failures >= MIRROR_GIVE_UP:
                    # Incomplete: nothing is deleted on a pass that did not see everything.
                    raise
                time.sleep(pause * 20)
                continue
            rows = [row for row in (item_row(r["qid"], r["linked"], found.get(r["qid"], {}))
                                    for r in batch) if row]
            counts.skipped += len(batch) - len(rows)
            seen.update(r.entity_id for r in rows)
            counts.seen += len(rows)
            write(conn, rows, embed, counts)
            time.sleep(pause)
    if failures == 0:
        counts.deleted = delete_missing(conn, "wikidata", seen)
    return counts


def _dsn() -> str:
    dsn = os.environ.get("SEARCH_DATABASE_URL") or os.environ.get("EVENTS_DATABASE_URL")
    if not dsn:
        raise SystemExit("SEARCH_DATABASE_URL (or EVENTS_DATABASE_URL) must be set")
    return dsn.replace("postgresql+asyncpg://", "postgresql://").replace(
        "postgresql+psycopg://", "postgresql://")


def _record_state(conn, state: dict) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO search.lex_state (key, value, updated_at)"
            " VALUES ('graph_index', %s, now())"
            " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
            (json.dumps(state),))
    conn.commit()


def main(argv: list[str] | None = None) -> int:
    global LAST_SUMMARY  # pylint: disable=global-statement
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", choices=("politician", "legislation", "wikidata"))
    parser.add_argument("--page", type=int, default=GRAPH_PAGE)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    ling = LinguisticsClient.from_env()
    if ling is None:
        raise SystemExit("LINGUISTICS_URL must be set")

    def embed(texts: list[str]) -> list[tuple[list[float], str]]:
        return ling.embed_batch(texts)

    driver = GraphDatabase.driver(os.environ["NEO4J_URI"],
                                  auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]))
    state: dict[str, Any] = {"computed_at": datetime.now(timezone.utc).isoformat()}
    status = 0
    try:
        with psycopg.connect(_dsn()) as conn:
            if args.only in (None, "politician"):
                state["politician"] = politician_pass(driver, conn, embed, args.page).__dict__
            if args.only in (None, "legislation"):
                state["legislation"] = legislation_pass(driver, conn, embed, args.page).__dict__
            if args.only in (None, "wikidata"):
                try:
                    state["wikidata"] = wikidata_pass(driver, conn, embed,
                                                      wm.WikidataMirror.from_env(),
                                                      args.page).__dict__
                except wm.MirrorUnavailable as exc:
                    state["wikidata"] = {"error": str(exc)[:200]}
                    status = 1
            _record_state(conn, state)
    finally:
        driver.close()
    LAST_SUMMARY = "; ".join(f"{k}: {v}" for k, v in state.items() if k != "computed_at")
    logger.info(LAST_SUMMARY)
    return status


if __name__ == "__main__":
    sys.exit(main())
