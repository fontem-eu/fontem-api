"""Verbatim CDM mirror of EU legislation from CELLAR into Virtuoso.

Architecture (gitops#290, decided 2026-07-10): CELLAR's metadata is
mirrored in its NATIVE CDM ontology — no vocabulary transformation
anywhere. History and delta are the same job: a date window is exported
via bounded, paged queries; the window's triples are written to a dated,
checksummed artifact on the NFS share FIRST; only then is the artifact
bulk-loaded into the mirror graph over paced HTTP. The endpoint is used
as a scheduled export mechanism producing versioned artifacts — never
ad-hoc harvesting. Depth: work + expression + manifestation (items /
content streams excluded).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import os
import time
from datetime import date, timedelta
from pathlib import Path

import httpx

from src.etl.data_description import DataDescription

DESCRIPTION = DataDescription(
    producer="mirror_cellar",
    label="EU Legislation (EUR-Lex)",
    theme="influence",
    summary=("The EU's legal acts: regulations, directives and decisions, with "
             "their dates and the acts they amend."),
    entities=("LegalAct",),
    coverage=(
        "The metadata of every EU legal act in the Publications Office's "
        "CELLAR repository, in its own ontology: dates of adoption and "
        "entry into force, the acts each one amends, implements or renews, "
        "subject and author. Texts are not mirrored, only their metadata."
    ),
    upstream="Publications Office of the European Union (CELLAR, EUR-Lex)",
    update_freq="daily",
    answers=(
        "Which acts amended a given EU regulation, and when",
        "Which EU act answered a citizens' initiative",
    ),
    use=(
        "The legal acts behind petitions and sanctions: which act answered a "
        "citizens' initiative, which acts make up a sanctions regime. The "
        "metadata is exported daily from CELLAR's SPARQL endpoint into our "
        "triple store and projected into the graph."
    ),
    references=(
        {
            "name": "CELLAR SPARQL endpoint (EU law and publications, EUR-Lex)",
            "publisher": "Publications Office of the European Union",
            "maintainer": "op-cellar-helpdesk@publications.europa.eu",
            "url": "https://publications.europa.eu/webapi/rdf/sparql",
            "licence": ("EUR-Lex metadata dedicated to the public domain (CC0 1.0); legal "
                        "documents reusable under Commission Decision 2011/833/EU"),
            "licence_url": "https://eur-lex.europa.eu/content/legal-notice/legal-notice.html",
        },
    ),
)

logger = logging.getLogger(__name__)

CELLAR_SPARQL = os.environ.get(
    "CELLAR_SPARQL_URL", "https://publications.europa.eu/webapi/rdf/sparql")
MIRROR_GRAPH = "http://data.fontem.eu/graph/mirror/cellar/eu"

# Page size for the work-list SELECT; CELLAR paginates reliably at this
# size without tripping its query cost limits.
WORK_PAGE = 200
# Works per CONSTRUCT closure call (VALUES block size).
CLOSURE_BATCH = 25
# Load chunking: flush on EITHER bound. The byte budget keeps the
# form-encoded INSERT body under Virtuoso's request limits (a 20k-triple
# body 400s); the triple cap keeps transactions small so the store
# checkpoints between chunks (OOM lessons — never one monolithic txn).
LOAD_CHUNK_TRIPLES = 2000
LOAD_CHUNK_BYTES = 1_500_000
LOAD_PAUSE_S = 0.5
# Months the daily delta exports again, the current one included. CELLAR
# keeps registering works under a month's document date for weeks after
# it ends: April 2026 held 948 works when May began and 1,230 by October.
RECENT_MONTHS = 3


def month_windows(start: date, end: date) -> list[tuple[str, str]]:
    """Half-open [first, next-first) ISO date pairs covering start..end
    by calendar month."""
    windows = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        windows.append((f"{y:04d}-{m:02d}-01", f"{ny:04d}-{nm:02d}-01"))
        y, m = ny, nm
    return windows


def work_list_query(win_start: str, win_end: str, offset: int) -> str:
    """Page of legal-resource work URIs whose document date falls in the
    window. Ordered so pagination is stable."""
    return f"""PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
SELECT ?w WHERE {{
  ?w a cdm:resource_legal ; cdm:work_date_document ?d .
  FILTER(?d >= "{win_start}"^^<http://www.w3.org/2001/XMLSchema#date>
      && ?d <  "{win_end}"^^<http://www.w3.org/2001/XMLSchema#date>)
}} ORDER BY ?w LIMIT {WORK_PAGE} OFFSET {offset}"""


def closure_queries(work_uris: list[str]) -> list[str]:
    """Three CONSTRUCTs per batch — verbatim CDM triples of the works,
    their expressions, and those expressions' manifestations. Three
    separate queries instead of one UNION: a FILTER(?s = ?w) in a UNION
    branch silently yields nothing (?w is unbound inside the branch —
    VALUES joins after branch evaluation), which dropped every
    work-level triple in the first MVP run. The patterns only WALK the
    FRBR chain; every matched triple is emitted exactly as stored."""
    values = " ".join(f"<{u}>" for u in work_uris)
    prefix = "PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>\n"
    return [
        prefix + f"""CONSTRUCT {{ ?w ?p ?o }}
WHERE {{ VALUES ?w {{ {values} }} ?w ?p ?o }}""",
        prefix + f"""CONSTRUCT {{ ?e ?p ?o }}
WHERE {{ VALUES ?w {{ {values} }}
  ?e cdm:expression_belongs_to_work ?w . ?e ?p ?o }}""",
        prefix + f"""CONSTRUCT {{ ?m ?p ?o }}
WHERE {{ VALUES ?w {{ {values} }}
  ?e cdm:expression_belongs_to_work ?w .
  ?m cdm:manifestation_manifests_expression ?e . ?m ?p ?o }}""",
    ]


#: CELLAR answers that pass if asked again. 406 among them: a June 2026
#: CONSTRUCT answered 406 Unacceptable once in prod (2026-10-29) and 200 when
#: the same window was exported again minutes later.
_TRANSIENT = (406, 429, 502, 503, 504)


def _cellar_post(client: httpx.Client, data: dict, headers: dict) -> httpx.Response:
    """POST to CELLAR with retry on throttling/transient failures.

    CELLAR intermittently answers 503/429 (and drops reads) under
    sustained export traffic; a single transient used to kill a whole
    year attempt (~30 min of paced work). Retries 4 times with
    exponential backoff before giving up.
    """
    delay = 30.0
    for attempt in range(5):
        try:
            r = client.post(CELLAR_SPARQL, data=data, headers=headers)
            if r.status_code in _TRANSIENT and attempt < 4:
                logger.warning("CELLAR %d — backoff %.0fs (attempt %d/5)",
                               r.status_code, delay, attempt + 1)
                time.sleep(delay)
                delay *= 2
                continue
            r.raise_for_status()
            return r
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            if attempt == 4:
                raise
            logger.warning("CELLAR %s — backoff %.0fs (attempt %d/5)",
                           type(exc).__name__, delay, attempt + 1)
            time.sleep(delay)
            delay *= 2
    raise RuntimeError("unreachable")


def fetch_window(client: httpx.Client, win_start: str, win_end: str):
    """Yield N-Triples lines for one window (paged; bounded calls)."""
    offset = 0
    while True:
        r = _cellar_post(
            client, {"query": work_list_query(win_start, win_end, offset)},
            {"Accept": "application/sparql-results+json"})
        works = [b["w"]["value"] for b in r.json()["results"]["bindings"]]
        if not works:
            return
        for i in range(0, len(works), CLOSURE_BATCH):
            for query in closure_queries(works[i:i + CLOSURE_BATCH]):
                rc = _cellar_post(client, {"query": query},
                                  {"Accept": "application/n-triples"})
                for line in rc.text.splitlines():
                    line = line.strip()
                    # CELLAR emits "# Empty NT" comment lines for
                    # zero-result CONSTRUCTs — legal N-Triples, but a
                    # '#' inside an INSERT DATA body comments out the
                    # rest of the line (it ate the closing braces on
                    # 1949 data). Comments are not triples; drop them.
                    if line and not line.startswith("#"):
                        yield line
        if len(works) < WORK_PAGE:
            return
        offset += WORK_PAGE


def verified_artifact(out_dir: Path, window_tag: str) -> "dict | None":
    """Existing artifact whose sha256 matches its manifest, else None.

    This is what makes retries polite to CELLAR: a year re-attempt must
    NOT re-export windows that already have a verified artifact on disk
    (observed: a flaky month caused the same year to be re-fetched from
    CELLAR five times in one day before this check existed).
    """
    path = out_dir / f"cellar-cdm-{window_tag}.nt.gz"
    mpath = out_dir / f"cellar-cdm-{window_tag}.manifest.json"
    if not (path.exists() and mpath.exists()):
        return None
    try:
        with open(mpath, encoding="utf-8") as fh:
            manifest = json.load(fh)
        sha = hashlib.sha256()
        with gzip.open(path, "rt", encoding="utf-8") as gz:
            for line in gz:
                sha.update(line.encode())
        if sha.hexdigest() != manifest.get("sha256_uncompressed"):
            logger.warning("window %s: artifact sha mismatch — will re-export",
                           window_tag)
            return None
        return manifest
    except (OSError, ValueError, EOFError):
        # includes gzip.BadGzipFile and truncated streams — the exact
        # corruption class that motivated this check
        return None


def write_artifact(lines, out_dir: Path, window_tag: str) -> dict:
    """Stream triples to a gzip N-Triples artifact + sha256 manifest.
    The artifact is the durable record; loading happens FROM it."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"cellar-cdm-{window_tag}.nt.gz"
    # Written aside and moved into place, so an export that dies halfway
    # leaves the previous artifact whole instead of a truncated one.
    part = path.with_name(path.name + ".part")
    sha = hashlib.sha256()
    n = 0
    with gzip.open(part, "wt", encoding="utf-8") as gz:
        for line in lines:
            gz.write(line + "\n")
            sha.update(line.encode() + b"\n")
            n += 1
    os.replace(part, path)
    manifest = {
        "source": CELLAR_SPARQL, "graph": MIRROR_GRAPH,
        "window": window_tag, "triples": n,
        "sha256_uncompressed": sha.hexdigest(),
        "artifact": path.name, "bytes": path.stat().st_size,
    }
    (out_dir / f"cellar-cdm-{window_tag}.manifest.json").write_text(
        json.dumps(manifest, indent=1))
    return manifest


def load_artifact(client: httpx.Client, update_url: str, path: Path,
                  pause_s: float = LOAD_PAUSE_S) -> int:
    """Paced INSERT of an N-Triples artifact into the mirror graph.
    Chunked so no single transaction can pressure the store; identical
    triples are naturally idempotent in the quad store."""
    loaded = 0
    chunk: list[str] = []
    chunk_bytes = 0

    def flush():
        nonlocal loaded, chunk_bytes
        if not chunk:
            return
        # Virtuoso's /sparql-auth silently prepends `define
        # sql:big-data-const 0`, which 400s on constant-heavy INSERT
        # bodies — override it, same workaround as the virtuoso sink.
        body = ("define sql:big-data-const 1\n"
                "INSERT DATA { GRAPH <" + MIRROR_GRAPH + "> { "
                + "\n".join(chunk) + " } }")
        # Virtuoso drops the connection during checkpoint write-stalls;
        # one transient drop used to fail the whole year attempt. Chunk
        # INSERTs are idempotent (same triples, same graph), so retrying
        # the chunk is always safe.
        for chunk_try in range(4):
            try:
                r = client.post(update_url, data={"query": body})
                if r.status_code >= 400:
                    logger.error("load chunk failed (%d): %s",
                                 r.status_code, r.text[:300])
                r.raise_for_status()
                break
            except (httpx.RemoteProtocolError, httpx.TimeoutException,
                    httpx.TransportError) as exc:
                if chunk_try == 3:
                    raise
                wait = 30 * (chunk_try + 1)
                logger.warning("chunk POST %s — retrying in %ds",
                               type(exc).__name__, wait)
                time.sleep(wait)
        loaded += len(chunk)
        chunk.clear()
        chunk_bytes = 0
        time.sleep(pause_s)

    with gzip.open(path, "rt", encoding="utf-8") as gz:
        for line in gz:
            line = line.strip()
            # belt-and-braces: artifacts written before the export-side
            # comment filter may still carry "# Empty NT" lines.
            if line and not line.startswith("#"):
                chunk.append(line)
                chunk_bytes += len(line)
            if len(chunk) >= LOAD_CHUNK_TRIPLES or chunk_bytes >= LOAD_CHUNK_BYTES:
                flush()
    flush()
    return loaded


def _resolve_range(parser, args) -> tuple[date, date]:
    if args.recent:
        first = date.today().replace(day=1)
        start = first
        for _ in range(RECENT_MONTHS - 1):
            start = (start - timedelta(days=1)).replace(day=1)
        return start, first
    if not (args.date_from and args.date_to):
        parser.error("--from/--to required unless --recent")
    return (date(*[int(x) for x in args.date_from.split("-")], 1),
            date(*[int(x) for x in args.date_to.split("-")], 1))


def main(argv=None) -> int:  # pylint: disable=too-many-locals
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="date_from",
                        help="window start, YYYY-MM")
    parser.add_argument("--to", dest="date_to",
                        help="window end (inclusive month), YYYY-MM")
    parser.add_argument("--recent", action="store_true",
                        help="delta mode for the daily cron: the current "
                             "month and the two before it, exported again "
                             "every run (implies --refresh) to catch late "
                             "publications and corrigenda")
    parser.add_argument("--refresh", action="store_true",
                        help="export every window again even when a "
                             "verified artifact exists; without it a walk "
                             "reuses them, so a retry does not re-export")
    parser.add_argument("--out", default=os.environ.get(
        "LEGISLATIVE_DATA_DIR", "/edgar-data/legislative/cellar"))
    parser.add_argument("--skip-load", action="store_true",
                        help="export artifacts only")
    args = parser.parse_args(argv)
    # Here, not under __main__: the cron runs this through _run_wrapper,
    # and a backfill without its per-window lines cannot be followed.
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    start, end = _resolve_range(parser, args)
    refresh = args.refresh or args.recent
    out_dir = Path(args.out)

    update_url = None
    if not args.skip_load:
        base = os.environ["VIRTUOSO_SPARQL_URL"].rstrip("/").removesuffix("/sparql")
        update_url = f"{base}/sparql-auth"

    totals = {"windows": 0, "triples": 0, "loaded": 0}
    # CELLAR's paged CONSTRUCTs stall past 300s on heavy month windows
    # (first seen: 2007-12 killed the prod walk's year 5x). Generous
    # default, env-tunable for the walk vs the small daily delta.
    cellar_timeout = float(os.environ.get("CELLAR_EXPORT_TIMEOUT", "600"))
    with httpx.Client(timeout=cellar_timeout) as cellar:
        auth_client = None
        if update_url:
            auth_client = httpx.Client(timeout=cellar_timeout, auth=httpx.DigestAuth(
                os.environ.get("VIRTUOSO_DBA_USER", "dba"),
                os.environ["VIRTUOSO_DBA_PASSWORD"]))
        for win_start, win_end in month_windows(start, end):
            tag = win_start[:7]
            # A verified artifact spares CELLAR a re-export when a walk is
            # retried. The delta must not reuse one: the artifact a month
            # got on its first day would stand for the whole month, which
            # froze October 2026 at 9 of its 703 works.
            manifest = None if refresh else verified_artifact(out_dir, tag)
            if manifest is not None:
                logger.info("window %s: verified artifact exists — "
                            "skipping CELLAR export", tag)
            else:
                manifest = write_artifact(
                    fetch_window(cellar, win_start, win_end), out_dir, tag)
                logger.info("window %s: %d triples -> %s",
                            tag, manifest["triples"], manifest["artifact"])
            totals["windows"] += 1
            totals["triples"] += manifest["triples"]
            if auth_client and manifest["triples"]:
                totals["loaded"] += load_artifact(
                    auth_client, update_url,
                    out_dir / manifest["artifact"])
        if auth_client:
            auth_client.close()
    logger.info("mirror run done: %s", totals)
    print(json.dumps(totals))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
