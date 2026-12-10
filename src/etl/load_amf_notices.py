"""AMF threshold-crossing notices into the stats store's ``amf`` schema
(France source #2, gitops#823).

    python -m src.etl.load_amf_notices                       # the last 45 days
    python -m src.etl.load_amf_notices --years 2006-2026     # a backfill
    python -m src.etl.load_amf_notices --years 2006-2026 --fetch-only
    python -m src.etl.load_amf_notices --years 2025-2026 --no-fetch

Fetches from BDIF (src/amf/bdif.py: one connection, paced, every file kept
once under the edgar-data export every environment reads), then reads each
notice (src/amf/parse.py) and loads it whole (src/amf/store.py): BDIF's
index fields, the header, the declarant, each crossing, the concert tables
row by row, the footnotes, the declaration of intent and the full text.
``--years`` picks the notices by their BDIF year for both steps; without
it, the run fetches the last ``--days`` and loads what that touched.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import psycopg
import requests

from src.amf import bdif, store
from src.amf.text import pdf_text
from src.etl.data_description import DataDescription

logger = logging.getLogger(__name__)

DESCRIPTION = DataDescription(
    producer="load_amf_notices",  # a literal: the registry reads it without importing
    label="AMF threshold-crossing notices (France)",
    theme="corporate",
    summary=(
        "Every notice the French market authority (AMF) publishes when a shareholder crosses "
        "5, 10, 15, 20, 25, 30, 33⅓, 50, 66⅔, 90 or 95% of a listed company's capital or "
        "votes: who, which company, when, up or down, and the shares, votes and percentages "
        "held after it; concerts broken down holder by holder; who controls whom (the "
        "footnotes); declarations of intent, exemptions from a takeover bid and shareholder "
        "pacts published with them."
    ),
    entities=("amf.notice", "amf.crossing", "amf.holding", "amf.position", "amf.footnote",
              "amf.notice_company", "amf.document"),
    coverage=(
        "Held in the statistics warehouse, not the knowledge graph: read the documentation "
        "article store-holdings, then query it with SQL. Companies listed on Euronext Paris "
        "(companies on Euronext Growth declare at fewer thresholds), from 2006 (a few 2001 "
        "notices) to today, "
        "about 23,000 notices. A notice is a snapshot when a threshold is crossed: a holder "
        "that stays between two thresholds appears once, and nothing below 5% is declared. "
        "The declarant's word: the AMF does not verify it. In the graph: each holder's "
        "latest stake as an OWNS edge (source_dataset amf-bdif) from the holder -- a "
        "Company, or a Person named with a title -- to the listed company, with "
        "pct_capital, pct_votes, shares, votes, as_of and the notice number; families, "
        "concerts and names that cannot be typed stay in SQL."
    ),
    upstream="AMF BDIF (bdif.amf-france.org), type SPDE",
    update_freq="daily",
    answers=(
        "Who holds more than 5% of LVMH, and through which companies?",
        "Which listed companies has a given holding company crossed thresholds in?",
        "How did the Arnault family's stake in LVMH move since 2006?",
        "Which notices declared a concert, and who was in it?",
    ),
    use=(
        "Daily, the platform reads the AMF's new notices and keeps each one whole, so "
        "who owns French listed companies can be followed back to 2006."
    ),
    references=(
        {
            "name": "BDIF, base des décisions et informations financières",
            "publisher": "Autorité des marchés financiers (AMF)",
            "maintainer": "AMF",
            "url": "https://bdif.amf-france.org/",
            "licence": ("AMF terms: personal, educational, associative or professional use; "
                        "credit ©Autorité des marchés financiers – droits réservés"),
            "licence_url": "https://www.amf-france.org/fr/mentions-legales-et-editoriales",
        },
    ),
)

#: Read by src.etl._run_wrapper into events.etl_run.summary.
LAST_SUMMARY: str | None = None

_FETCHED, _FAILED = "documents_fetched", "failed"

#: More notices failing to load than this share fails the run.
MAX_FAILED_SHARE = 0.02


def _years(text: str) -> list[int]:
    """'2006-2026' or '2025,2026' -> the years."""
    years: list[int] = []
    for part in text.split(","):
        a, _, b = part.partition("-")
        years.extend(range(int(a), int(b or a) + 1))
    return sorted(set(years))


def fetch(client: bdif.Bdif, cache: bdif.Cache, windows: list[tuple[date, date]]) -> Counter:
    """Keep every notice of the windows and its documents; returns counts."""
    outcome: Counter = Counter()
    for start, end in windows:
        for record in client.notices(start, end):
            outcome["notices"] += 1
            outcome["records_changed"] += cache.save_record(record)
            for doc in bdif.documents(record):
                if not cache.has_document(record, doc):
                    outcome[_keep_document(client, cache, record, doc)] += 1
                    if outcome[_FETCHED] and outcome[_FETCHED] % 200 == 0:
                        logger.info("fetched %d documents (%d requests)",
                                    outcome[_FETCHED], client.requests)
        logger.info("%s..%s: %s", start, end, dict(outcome))
    return outcome


def _keep_document(client: bdif.Bdif, cache: bdif.Cache, record: dict[str, Any],
                   doc: dict[str, Any]) -> str:
    """Fetch and keep one document; returns the counter it adds to. A
    document BDIF lists but no longer serves (212C0884's .htm: 404, its .pdf
    is there) is skipped, not the run; a 5xx still raises."""
    try:
        data = client.document(doc["path"])
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status is None or status >= 500:
            raise
        logger.warning("%s: %s not served (%s)", record.get("numero"), doc.get("nomFichier"),
                       status)
        return "documents_missing"
    cache.save_document(record, doc, data)
    return _FETCHED


def _read(cache: bdif.Cache, record: dict[str, Any]) -> list[store.Document]:
    return [store.Document(doc, cache.read_document(record, doc)) for doc in bdif.documents(record)]


def _text(docs: list[store.Document]) -> tuple[str, int]:
    """The notice's text: its regulator document (the AMF's own), else the
    first PDF it has."""
    pdfs = [d for d in docs if d.data and bdif.doc_format(d.entry) == "PDF"]
    pdfs.sort(key=lambda d: not d.entry.get("docRegulateur", False))
    if not pdfs:
        return "", 0
    return pdf_text(pdfs[0].data)


def load(dsn: str, cache: bdif.Cache, records: list[dict[str, Any]]) -> Counter:
    """Load the records' notices; returns how many were loaded, current, failed."""
    outcome: Counter = Counter()
    with psycopg.connect(dsn, autocommit=True) as conn:
        store.ensure_schema(conn)
        for record in records:
            docs = _read(cache, record)
            try:
                outcome[store.load_notice(conn, record, docs, lambda d=docs: _text(d))] += 1
            except Exception as exc:  # pylint: disable=broad-except
                # One unreadable notice (a broken PDF, a value the store refuses)
                # must not stop the other 23,000; the share is checked below.
                logger.warning("not loaded: %s: %s", record.get("numero"), exc)
                outcome[_FAILED] += 1
            done = sum(outcome.values())
            if done % 1000 == 0:
                logger.info("%d notices: %s", done, dict(outcome))
        outcome.update({f"held_{k}": v for k, v in store.counts(conn).items()})
    return outcome


def _events_dsn() -> str:
    """The environment's events database, as psycopg takes it."""
    return os.environ["EVENTS_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")


def _latest_stakes(stats_dsn: str) -> list:
    """Each holder's latest stake, from the store."""
    from src.amf import graph  # pylint: disable=import-outside-toplevel
    with psycopg.connect(stats_dsn) as conn:
        return graph.latest_stakes(conn.execute(graph.LATEST_SQL).fetchall())


def _reconcile(stakes, state, sinks, session) -> dict[str, int]:
    """The graph step's --reconcile, reading the graph and the event log."""
    from src.amf import reconcile  # pylint: disable=import-outside-toplevel
    with psycopg.connect(_events_dsn()) as events:
        return reconcile.reconcile(stakes, state, sinks, reconcile.Graph(
            owns=lambda: reconcile.owns_in_graph(session),
            holds=lambda iris: reconcile.holds_in_graph(session, iris),
            minters=lambda iris: reconcile.minters_in_log(events, iris)))


def emit_graph(stats_dsn: str, reconcile: bool = False) -> dict[str, int]:
    """Each holder's latest stake into the graph (src/amf/graph.py): OWNS
    edges from the holder to the issuer, identities resolved through the
    consolidator (exact matches only), issuers found by ISIN in the graph.
    ``reconcile``: every stake again, then retract what this reading no
    longer makes (src/amf/reconcile.py)."""
    # pylint: disable=import-outside-toplevel
    import httpx
    from fontem_events import EventLog
    from neo4j import GraphDatabase

    from src.amf import graph
    from src.etl._http import HTTP_HEADERS
    from src.etl.registers import common

    stakes = _latest_stakes(stats_dsn)
    state = common.PgState(_events_dsn())
    driver = GraphDatabase.driver(os.environ["NEO4J_URI"], auth=(
        os.environ.get("NEO4J_USER", "neo4j"), os.environ["NEO4J_PASSWORD"]))
    try:
        with httpx.Client(timeout=httpx.Timeout(60, read=300), headers=HTTP_HEADERS) as client, \
                driver.session() as session:
            committer = graph.Committer(EventLog.from_env())
            sinks = graph.Sinks(
                resolve=graph.consolidator_resolve(client),
                listed=lambda isins: graph.isins_in_graph(session, isins),
                emit=committer.emit, checkpoint=committer.checkpoint)
            if not reconcile:
                return graph.run(stakes, state, sinks)
            return _reconcile(stakes, state, sinks, session)
    finally:
        driver.close()
        state.close()


def main(argv: list[str] | None = None) -> int:  # pylint: disable=too-many-locals
    """CLI entry point."""
    global LAST_SUMMARY  # pylint: disable=global-statement
    parser = argparse.ArgumentParser(prog="load_amf_notices", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cache-dir", type=Path,
                        default=Path(os.environ.get("AMF_CACHE_DIR", "/edgar-data/amf")))
    parser.add_argument("--years", help="BDIF years, e.g. 2006-2026 (default: the last --days)")
    parser.add_argument("--days", type=int, default=45, help="without --years: how far back")
    parser.add_argument("--fetch-only", action="store_true", help="keep files; load nothing")
    parser.add_argument("--no-fetch", action="store_true", help="load from the cache only")
    parser.add_argument("--pause", type=float, default=bdif.PAUSE,
                        help="seconds between two requests to BDIF")
    parser.add_argument("--limit", type=int, default=0, help="at most N notices (trials)")
    parser.add_argument("--no-graph", action="store_true",
                        help="load the store only; emit no holder -> company edges")
    parser.add_argument("--reconcile", action="store_true",
                        help="emit every stake, then retract the AMF edges and AMF-minted "
                             "nodes this reading no longer makes (needs neo4j-sink and "
                             "embedding-sink that know RetractRelationship/RetractMintedEntity)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cache = bdif.Cache(args.cache_dir)
    today = date.today()
    if args.years:
        years = _years(args.years)
        windows = [(date(y, 1, 1), date(y, 12, 31)) for y in years]
    else:
        years = None
        windows = [(today - timedelta(days=args.days), today)]
    fetched: Counter = Counter()
    if not args.no_fetch:
        fetched = fetch(bdif.Bdif(pause=args.pause), cache, windows)
    if args.fetch_only:
        LAST_SUMMARY = f"fetched: {dict(fetched)}"
        logger.info("summary: %s", LAST_SUMMARY)
        return 0
    if years is not None:
        records = list(cache.records(years))
    else:
        start = (today - timedelta(days=args.days)).isoformat()
        records = [r for r in cache.records(sorted({today.year - 1, today.year}))
                   if (r.get("dateInformation") or r.get("datePublication") or "")[:10] >= start]
    if args.limit:
        records = records[:args.limit]
    dsn = os.environ["STATS_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    outcome = load(dsn, cache, records)
    LAST_SUMMARY = (f"{len(records)} notices: {outcome['loaded']} loaded, {outcome['current']} "
                    f"current, {outcome[_FAILED]} failed; fetched "
                    f"{fetched.get(_FETCHED, 0)} documents; held "
                    f"{outcome['held_notices']} notices ({outcome['held_full']} fully read) on "
                    f"{outcome['held_issuers']} issuers")
    if not args.no_graph:
        edges = emit_graph(dsn, reconcile=args.reconcile)
        LAST_SUMMARY += (f"; graph: {edges['emitted']} stakes emitted, {edges['unchanged']} "
                         f"unchanged, {edges['issuers_listed']} issuers by ISIN, "
                         f"{edges['issuers_minted']} minted, {edges['holders_found']} holders "
                         f"found, {edges['holders_minted']} minted, {edges['persons']} persons")
        if args.reconcile:
            LAST_SUMMARY += (f"; reconcile: {edges['edges_retracted']} edges and "
                             f"{edges['entities_retracted']} nodes retracted, kept "
                             f"{edges['kept_other_producer']} another loader's, "
                             f"{edges['kept_identifier']} with an identifier, "
                             f"{edges['kept_linked']} linked elsewhere, "
                             f"{edges['not_in_graph']} not in the graph; "
                             f"{edges['stakes_forgotten']} stakes forgotten")
    logger.info("summary: %s", LAST_SUMMARY)
    if records and outcome[_FAILED] > MAX_FAILED_SHARE * len(records):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
