"""France's regulated information (AMF, DILA "info-financière"), whole.

Six steps, each resumable; a run does them in order:

1. index: the metadata of every information unit, in bulk from DILA's
   Opendatasoft export, into the stats store's ``infofin`` schema
   (src/infofin/index.py). The first run reads all of it (~540k units since
   2008); a daily run reads the units sent since the newest held, less a
   week for late corrections.
2. files: the content file of each unit, fetched once from DILA into the
   object store (src/infofin/cache.py), ESEF annual reports first, then the
   newest; ``--max-files`` bounds a run.
3. numbers: each kept PDF read once for the official numbers it prints (LEI,
   ISIN, SIREN and other register numbers; src/infofin/numbers.py), into
   ``infofin.doc_number``. Nothing is asked of DILA.
4. facts: the kept PDFs of the types that state them read for shares and
   voting rights, for buybacks and for owners (src/infofin/facts.py,
   info-financiere-parser), once per version of each reader. Nothing is asked of DILA.
5. graph: one :Disclosure per unit, FILED_BY its company: by LEI, ISIN, the
   only LEI its issuer gives on other units (src/infofin/graph.py) or the
   number its issuer's documents print (src/infofin/issuers.py), which also
   outrank an LEI or ISIN whose company they never print; only what changed is
   emitted (``--again``: every unit is checked, after a change of rule).
6. holders: each company an owners' table names, a record of its issuer with
   an ``owns`` edge carrying its stakes (src/infofin/holders.py); persons and
   families stay in the tables. Only what changed is emitted; a record no
   table names any more is taken back.

``--sample N`` (shared): the N newest units and the 20 newest ESEF reports
only, through all six steps.

Usage::

    python -m src.etl.load_info_financiere --all                 # first load, all units
    python -m src.etl.load_info_financiere                       # daily
    python -m src.etl.load_info_financiere --sample 2000         # shared
    python -m src.etl.load_info_financiere --steps files --max-files 200000 --pause 0.3
    python -m src.etl.load_info_financiere --steps numbers --max-reads 600000 --readers 3
    python -m src.etl.load_info_financiere --steps facts --max-reads 100000 --readers 3
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import psycopg
import requests
from fontem_events import EventLog
from neo4j import GraphDatabase

from src.etl.data_description import DataDescription
from src.etl.dry_run_log import DryRunEventLog
from src.infofin import cache, facts, graph, holders, index, issuers, reading

logger = logging.getLogger(__name__)

PRODUCER = "load_info_financiere"
USER_AGENT = "dargle-etl/1.0 (open-data re-use; info-financiere bulk, one connection)"
#: A daily run re-reads the last week: corrections and late units.
OVERLAP = timedelta(days=7)
EMIT_BATCH = 2000
#: The advisory lock the files step holds (one fetcher of DILA's files at a time).
FILES_LOCK = 718_210_001
#: The one the numbers step holds: a daily run leaves a first read's files to it.
NUMBERS_LOCK = 718_210_002
#: The facts step's, one a kind: this and the numbers after it.
FACTS_LOCK = 718_210_010
#: Files asked of the object store at once.
FETCHERS = 6

#: Read by src.etl._run_wrapper into events.etl_run.summary.
LAST_SUMMARY: str | None = None

DESCRIPTION = DataDescription(
    producer="load_info_financiere",  # a literal: the registry reads it without importing
    label="Regulated information of French listed companies (AMF, info-financière)",
    theme="securities",
    summary=(
        "Everything companies listed in France must publish and file with the market "
        "regulator (AMF) since 2008: results and other press releases, annual and half-year "
        "financial reports (with their ESEF accounts), voting rights and share capital, "
        "share buybacks, inside information, prospectus and governance notices."
    ),
    entities=("Disclosure", "infofin.unit", "infofin.type", "infofin.file",
              "infofin.doc_number", "infofin.share_count", "infofin.buyback",
              "infofin.buyback_trade", "infofin.shareholder"),
    coverage=(
        "Every information unit DILA publishes for the AMF, about 540,000 since April 2008, "
        "each with its issuer (name, LEI, ISIN, ticker), document type in the AMF's "
        "classification (French and English labels), title, language, dates sent to the AMF "
        "and to the market, whether it corrects or adds to an earlier unit, and its file "
        "(PDF mostly; ESEF zip for annual reports since 2021). On the graph each is a "
        "Disclosure of system fr-info-financiere, FILED_BY the company with that LEI or "
        "listed under that ISIN, or the one whose number (LEI, SIREN) its PDFs print under a "
        "similar name; units of issuers the graph does not hold have no FILED_BY. "
        "The files are kept; the PDFs are read for the official numbers they print (LEI, "
        "ISIN, company register numbers), not kept as text. The monthly notices are read for "
        "the company's shares and voting rights, by date (infofin.share_count); the buyback "
        "notices for what stood on the liquidity account, the shares bought and sold by day "
        "and venue, and the terms of buyback programmes (infofin.buyback_*); the annual "
        "reports for who owns the company: holders, shares, votes and their percentages, by "
        "date, groups and concerts with their members (infofin.shareholder)."
    ),
    upstream="DILA, info-financière (Mécanisme officiel de stockage des informations réglementées)",
    update_freq="daily",
    answers=(
        "What did LVMH publish as regulated information in 2025?",
        "When did a company publish its annual financial report, and where is the file?",
        "Which French listed companies announced share buybacks this month?",
        "Which announcements corrected an earlier one?",
        "How many shares and voting rights did a company have, month by month since 2007?",
        "How many of its own shares did a company buy back last year, and at what price?",
        "Who owned Hermès, L'Oréal or Kering in 2010, and how much of their votes?",
    ),
    use=(
        "Daily, the platform reads the new units from DILA's index, keeps each file once, "
        "and adds each unit to its company's record, so a company's filings can be read "
        "next to its accounts and owners; the annual reports' ESEF accounts feed the "
        "financial statements."
    ),
    references=({
        "name": "Info-financière: flux d'informations réglementées (flux-amf-new-prod)",
        "publisher": "Direction de l'information légale et administrative (DILA)",
        "maintainer": "Autorité des marchés financiers (AMF)",
        "url": "https://www.data.gouv.fr/fr/datasets/info-financiere/",
        "licence": "Licence Ouverte 2.0",
        "licence_url": "https://www.etalab.gouv.fr/licence-ouverte-open-licence/",
        "citation": "Info-financiere.gouv.fr/DILA, https://echanges.dila.gouv.fr/OPENDATA/AMF/",
    },),
)


def _session() -> requests.Session:
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    return session


#: Reads of one export before a short one fails the run: the server can cut a
#: long stream with no error (prod 2026-12-16: 515,873 of 542,515).
EXPORT_TRIES = 3


def _read_export(conn, session, url: str, expected: int) -> Counter:
    """Read one export until it holds ``expected`` records, at most
    EXPORT_TRIES times; what a short read wrote is kept."""
    counts: Counter = Counter()
    for attempt in range(1, EXPORT_TRIES + 1):
        with session.get(url, stream=True, timeout=3600) as resp:
            resp.raise_for_status()
            result = index.write(conn, index.jsonl(resp.iter_lines()))
        counts.update(written=result.changed, unkeyed=result.unkeyed)
        counts["read"] = result.read
        if result.read >= expected:
            return counts
        logger.warning("index: export cut short (%d of %d records), read %d of %d",
                       result.read, expected, attempt, EXPORT_TRIES)
    raise RuntimeError(f"index export short after {EXPORT_TRIES} reads: "
                       f"{counts['read']} of {expected} records")


def _expected(session, *, since=None, where=None, limit=None) -> int:
    resp = session.get(index.count_url(since=since, where=where), timeout=120)
    resp.raise_for_status()
    total = int(resp.json()["total_count"])
    return min(total, limit) if limit is not None else total


def step_index(conn, session, *, full: bool, sample: int | None) -> Counter:
    """Read the index (all, sample or since the newest held) and the types."""
    index.ensure_schema(conn)
    counts: Counter = Counter()
    resp = session.get(index.type_export_url(), timeout=120)
    resp.raise_for_status()
    counts["types"] = index.write_types(conn, index.jsonl(resp.iter_lines()))
    if sample:
        reads = [{"limit": sample}, {"where": index.ESEF_ONLY, "limit": 20}]
    elif full:
        reads = [{}]
    else:
        newest = index.newest_sent(conn)
        reads = [{"since": (newest - OVERLAP) if newest else None}]
    for read in reads:
        url = index.export_url(**read, order_desc="limit" in read)
        counts.update(_read_export(conn, session, url, _expected(session, **read)))
        logger.info("index: %s", dict(counts))
    return counts


def step_files(conn, session, *, max_files: int, pause: float,
               formats: list[str] | None) -> Counter:
    """Fetch files not kept yet, up to ``max_files``."""
    cache.ensure_schema(conn)
    store = cache.Cache.from_env()
    if store is None:
        logger.warning("files: INFOFIN_CACHE_* unset; nothing fetched")
        return Counter(skipped_no_cache=1)
    # One fetcher at a time: the daily run passes over its files while a
    # first load's Job (days long) holds the lock, and DILA is asked once.
    if not conn.execute("SELECT pg_try_advisory_lock(%s)", (FILES_LOCK,)).fetchone()[0]:
        logger.info("files: another run is fetching; this one leaves the files to it")
        return Counter(skipped_busy=1)
    try:
        return _fetch_files(conn, session, store, max_files=max_files, pause=pause,
                            formats=formats)
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (FILES_LOCK,))


def _fetch_files(  # pylint: disable=too-many-arguments
        conn, session, store, *, max_files: int, pause: float,
        formats: list[str] | None) -> Counter:
    counts: Counter = Counter()
    while counts["asked"] < max_files:
        paths = cache.missing(conn, formats=formats, limit=min(1000, max_files - counts["asked"]))
        if not paths:
            break
        counts["asked"] += len(paths)
        counts.update(cache.fetch(conn, store, session, paths, pause=pause))
        logger.info("files: %s", dict(counts))
    return counts


def step_numbers(conn, *, max_reads: int, readers: int) -> Counter:
    """Read the kept PDFs this version of the reader has not read, up to ``max_reads``."""
    reading.ensure_schema(conn)
    store = cache.Cache.from_env()
    if store is None:
        logger.warning("numbers: INFOFIN_CACHE_* unset; nothing read")
        return Counter(skipped_no_cache=1)
    if not conn.execute("SELECT pg_try_advisory_lock(%s)", (NUMBERS_LOCK,)).fetchone()[0]:
        logger.info("numbers: another run is reading; this one leaves the files to it")
        return Counter(skipped_busy=1)
    try:
        return _read_files(conn, store, max_reads=max_reads, readers=readers)
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (NUMBERS_LOCK,))


def _read_files(conn, store, *, max_reads: int, readers: int) -> Counter:
    counts: Counter = Counter()
    after, left = "", max_reads
    with reading.Readers(readers) as workers, ThreadPoolExecutor(FETCHERS) as fetchers:
        while left > 0 and (page := reading.pending(conn, after=after, limit=min(2000, left))):
            after, left = page[-1][0], left - len(page)
            for batch in reading.batches(page):
                counts.update(reading.read_batch(conn, store, workers, fetchers, batch))
            logger.info("numbers: %s", dict(counts))
    return counts


def step_facts(conn, *, kinds: list[str], max_reads: int, readers: int) -> Counter:
    """Read the filings that state each kind of fact and that its reader's
    version has not read, up to ``max_reads`` a kind."""
    reading.ensure_schema(conn)
    graph.ensure_schema(conn)
    facts.ensure_schema(conn)
    store = cache.Cache.from_env()
    if store is None:
        logger.warning("facts: INFOFIN_CACHE_* unset; nothing read")
        return Counter(skipped_no_cache=1)
    counts: Counter = Counter()
    for name in kinds:
        lock = FACTS_LOCK + list(facts.KINDS).index(name)
        if not conn.execute("SELECT pg_try_advisory_lock(%s)", (lock,)).fetchone()[0]:
            logger.info("facts: another run is reading %s; this one leaves it", name)
            counts[f"{name} skipped_busy"] += 1
            continue
        try:
            for given in facts.read_all(conn, store, name, max_reads=max_reads, readers=readers):
                counts.update(given)
                logger.info("facts: %s", dict(counts))
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (lock,))
    return counts


def _send(log, bodies: list[dict]) -> None:
    """Emit the UpsertDisclosure of each body, in one batch."""
    with log.batch(uuid.uuid4(), producer=PRODUCER) as emit:
        for body in bodies:
            iri = graph.IRI.format(body["disclosure_id"].replace("/", "-"))
            emit.upsert("UpsertDisclosure", iri=iri, domain="disclosure", payload=body)


def _emit(conn, log, units: list[dict], found: dict, counts: Counter) -> None:
    """Emit the units of one page whose disclosure changed; note them all.
    ``found``: graph.companies of the page."""
    changed, rows = [], []
    for unit in units:
        filer = found.get((unit["agent"], unit["uin"]))
        company = filer.company if filer else None
        counts["by_issuer_lei"] += bool(filer and filer.inferred_lei)
        counts["by_printed_number"] += bool(filer and filer.printed)
        counts["overruled"] += bool(filer and filer.overruled)
        body = graph.payload(unit, filer)
        dig = graph.digest(body)
        rows.append((unit["agent"], unit["uin"], dig, company))
        if dig != unit["digest"]:
            changed.append(body)
        counts["with_company" if company else "without_company"] += 1
    if changed:
        _send(log, changed)
    if not isinstance(log, DryRunEventLog):
        graph.record_emitted(conn, rows)
    counts["emitted"] += len(changed)
    counts["unchanged"] += len(units) - len(changed)


def step_graph(conn, driver, log, again: bool = False) -> Counter:
    """Emit the units that changed since they were last emitted; ``again``:
    check every unit's filer (after a change of rule), emit those that changed."""
    graph.ensure_schema(conn)
    reading.ensure_schema(conn)
    by_issuer = graph.issuer_leis(conn)
    with driver.session() as session:
        documents = issuers.documents(conn, session)
    logger.info("graph: the documents of %d issuers name their company, overrule %d LEIs",
                len(documents.named), len(documents.overruled))
    counts: Counter = Counter()
    after = ("", "")
    while units := graph.pending(conn, after=after, limit=EMIT_BATCH, again=again):
        after = (units[-1]["agent"], units[-1]["uin"])
        with driver.session() as session:
            found = graph.companies(session, units, by_issuer, documents)
        _emit(conn, log, units, found, counts)
        logger.info("graph: %s", dict(counts))
    return counts


def step_holders(conn, log) -> Counter:
    """Emit the company holders of the owners' tables that changed, take back those no
    table names any more (src/infofin/holders.py)."""
    facts.ensure_schema(conn)
    holders.ensure_schema(conn)
    done = holders.plan(conn)
    if done.events:
        holders.send(log, done.events, producer=PRODUCER)
    if not isinstance(log, DryRunEventLog):
        holders.record_emitted(conn, done)
    counts = Counter(holders.counted(done))
    logger.info("holders: %s", dict(counts))
    return counts


def _graph_driver():
    uri = os.environ.get("NEO4J_URI", "bolt://neo4j:7687")
    auth = (os.environ.get("NEO4J_USER", "neo4j"), os.environ.get("NEO4J_PASSWORD", ""))
    return GraphDatabase.driver(uri, auth=auth)


def main(argv=None) -> int:  # pylint: disable=too-many-locals
    global LAST_SUMMARY  # pylint: disable=global-statement
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--all", action="store_true", help="read the whole index")
    parser.add_argument("--sample", type=int, default=None,
                        help="the N newest units and the 20 newest ESEF reports only (shared)")
    parser.add_argument("--steps", default="index,files,numbers,facts,graph,holders",
                        help="which steps, comma-separated (default all six)")
    parser.add_argument("--kinds", default=",".join(facts.KINDS),
                        help="which facts the facts step reads (default all)")
    parser.add_argument("--max-files", type=int, default=5000,
                        help="files to fetch in this run at most (default 5000)")
    parser.add_argument("--pause", type=float, default=cache.PAUSE,
                        help="seconds between two file requests")
    parser.add_argument("--formats", default=None,
                        help="fetch only these file formats, e.g. zip,xhtml")
    parser.add_argument("--max-reads", type=int, default=20000,
                        help="PDFs to read for numbers, and for each kind of fact, in this "
                        "run at most (default 20000)")
    parser.add_argument("--readers", type=int, default=1,
                        help="processes reading PDFs (default 1)")
    parser.add_argument("--again", action="store_true",
                        help="graph step: check every unit's filer, not only the units that "
                        "changed (after a change of rule); only what changed is emitted")
    parser.add_argument("--dry-run", action="store_true", help="emit nothing to the graph")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    steps = {s.strip() for s in args.steps.split(",") if s.strip()}
    dsn = os.environ["STATS_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    started = time.monotonic()
    summary: dict[str, Counter] = {}
    session = _session()
    with psycopg.connect(dsn, autocommit=True) as conn:
        if "index" in steps:
            summary["index"] = step_index(conn, session, full=args.all, sample=args.sample)
        if "files" in steps:
            formats = args.formats.split(",") if args.formats else None
            summary["files"] = step_files(conn, session, max_files=args.max_files,
                                          pause=args.pause, formats=formats)
        if "numbers" in steps:
            summary["numbers"] = step_numbers(conn, max_reads=args.max_reads, readers=args.readers)
        if "facts" in steps:
            summary["facts"] = step_facts(conn, kinds=args.kinds.split(","),
                                          max_reads=args.max_reads, readers=args.readers)
        if steps & {"graph", "holders"}:
            log = EventLog.from_env() if not args.dry_run else DryRunEventLog()
            try:
                if "graph" in steps:
                    driver = _graph_driver()
                    try:
                        summary["graph"] = step_graph(conn, driver, log, again=args.again)
                    finally:
                        driver.close()
                if "holders" in steps:
                    summary["holders"] = step_holders(conn, log)
            finally:
                log.close()
    LAST_SUMMARY = "; ".join(f"{k}: {dict(v)}" for k, v in summary.items())
    logger.info("done in %.0f s: %s", time.monotonic() - started, LAST_SUMMARY)
    return 0


if __name__ == "__main__":
    sys.exit(main())
