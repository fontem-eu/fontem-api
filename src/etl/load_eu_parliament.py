"""Load the European Parliament's plenary: what was said and how it voted.

One program for the archive and for the news. A run compares the sittings
the Parliament lists with the ones loaded and fetches what is missing, so the
first run loads everything since July 2021 and later runs load the newest
sitting. A report the Parliament revises, which it does for months, is
fetched again and emitted only if its content changed.

Each sitting is its own unit: fetched whole, kept as a checksummed artifact
on the NFS share, emitted in one batch, recorded. A run that dies resumes at
the next sitting.

The text comes from the Open Data API. The website's report pages refuse
automated clients; its RSS feed does not, and says which reports are out, so
a sitting the API does not have yet is logged as waiting and its delay is on
record (events.parliament_sitting: report_published_at, first_text_at).

GDPR: politicians' names, countries, groups, speeches and votes are the
public record of their office, published by the Parliament. Birth dates,
addresses, e-mails and personal accounts in its member records are not taken.

Usage:
    python -m src.etl.load_eu_parliament                       # what is missing
    python -m src.etl.load_eu_parliament --from 2026-09-01     # only since then
    python -m src.etl.load_eu_parliament --refresh-procedures  # law produced since
    python -m src.etl.load_eu_parliament --replay              # re-read the artifacts
    python -m src.etl.load_eu_parliament --dry-run --from ...  # parse, emit nothing
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import logging
import os
import pathlib
import sys
import uuid
from collections import Counter
from typing import Iterable

import httpx
from fontem_event_schemas import EventValidationError, validate
from fontem_events import EventLog

from src.etl.data_description import DataDescription
from src.etl.load_conflicts import ID
from src.etl.parliament import records, tallies
from src.etl.parliament.source import FIRST_SITTING, Parliament, SourceError
from src.etl.parliament.state import Loaded, SittingStore

DESCRIPTION = DataDescription(
    producer="load_eu_parliament",
    label="European Parliament debates and votes",
    theme="influence",
    summary=("What is said in the European Parliament's plenary, word for word, and how "
             "each member votes."),
    entities=("Politician", "LegislativeProcedure", "Debate", "Speech", "ParliamentVote"),
    coverage=(
        "Every plenary sitting since July 2021: speeches, written statements and oral "
        "explanations of vote, in the language they were made in and in English, and every "
        "roll-call vote. Committee meetings are not included: the Parliament publishes no "
        "transcript of them. English text of a speech made in another language is the "
        "Parliament's translation, mostly by machine; the original is the one to quote."
    ),
    upstream="European Parliament Open Data Portal; CELLAR for the acts adopted",
    update_freq="every three hours; a report appears the day after the sitting or later",
    answers=(
        "What did members say about the digital euro in plenary this year",
        "How did a member vote on the directive on violence against women",
        "Which debates led to a given EU law",
    ),
    use=("Debates and votes linked to the politician, the country, the legislative procedure and "
         "the EU law it produced, each by the Parliament's own identifier. New and revised "
         "reports are read every three hours through the event log into the graph."),
    references=(
        {
            "name": "European Parliament Open Data Portal",
            "publisher": "European Parliament",
            "url": "https://data.europarl.europa.eu/",
            "licence": ("Reuse authorised, commercial or not, with acknowledgement: "
                        "© European Union – Source: European Parliament"),
            "licence_url": "https://www.europarl.europa.eu/legal-notice/en/",
        },
        {
            "name": "CELLAR SPARQL endpoint (EU law and publications, EUR-Lex)",
            "publisher": "Publications Office of the European Union",
            "url": "https://publications.europa.eu/webapi/rdf/sparql",
            "licence": "EUR-Lex metadata dedicated to the public domain (CC0 1.0)",
            "licence_url": "https://eur-lex.europa.eu/content/legal-notice/legal-notice.html",
        },
    ),
)

logger = logging.getLogger(__name__)

PRODUCER = "load_eu_parliament"
DOMAIN = "parliament"

#: Terms whose members sat since FIRST_SITTING.
_TERMS = (9, 10)
#: What a sitting's own data can go wrong with. It is reported and the other
#: sittings load; the event log or the disk failing stops the run.
_BAD_SITTING = (SourceError, httpx.HTTPError, EventValidationError, SyntaxError,
                KeyError, TypeError, ValueError)
#: How long until a sitting with speeches the API could not serve is tried again.
_RETRY_BROKEN = dt.timedelta(days=7)
#: How far back --refresh-procedures looks: law follows the vote by months.
_REFRESH_DAYS = 900

_EVENTS = {
    "Politician": ("UpsertPolitician", "person_id"),
    "LegislativeProcedure": ("UpsertLegislativeProcedure", "process_id"),
    "Debate": ("UpsertDebate", "debate_id"),
    "Speech": ("UpsertSpeech", "speech_id"),
    "ParliamentVote": ("UpsertParliamentVote", "vote_id"),
}


def due(listed: Iterable[dt.date], loaded: dict[dt.date, Loaded],
        revised: dict[dt.date, dt.datetime], now: dt.datetime) -> list[dt.date]:
    """Sittings to fetch, oldest first: held and not loaded, revised at the
    source since, or loaded a week ago without speeches it could not serve."""
    def wanted(day: dt.date) -> bool:
        if day not in loaded:
            return True
        last = loaded[day]
        return (day in revised and revised[day] > last.loaded_at) or (
            last.broken > 0 and now - last.loaded_at > _RETRY_BROKEN)
    return sorted({day for day in listed
                   if FIRST_SITTING <= day <= now.date() and wanted(day)})


class Directory:
    """Politicians and procedures, each looked up once per run."""

    def __init__(self, source: Parliament) -> None:
        self._source = source
        self._members: set[str] | None = None
        self._bodies: dict[str, dict] = {}
        self._people: set[str] = set()
        self._procedures: dict[str, dict] = {}

    def politicians(self, sitting: records.Sitting) -> list[dict]:
        """Payloads for the people of a sitting this run has not emitted."""
        if self._members is None:
            self._members = set().union(*(self._source.member_ids(t) for t in _TERMS))
        new = sitting.person_ids - self._people
        members = list(self._source.members(new & self._members))
        bodies = set().union(*(records.affiliation_ids(m) for m in members)) - set(self._bodies)
        self._bodies.update((b["identifier"], b) for b in self._source.bodies(bodies))
        out = [records.parse_member(m, self._bodies) for m in members]
        out += [records.other_speaker(person, sitting.speakers[person])
                for person in sorted(new - self._members)
                if sitting.speakers.get(person, {}).get("name")]
        self._people |= {p["person_id"] for p in out}
        return out

    def procedures(self, ids: set[str]) -> list[dict]:
        """The API's records of these procedures."""
        new = ids - set(self._procedures)
        self._procedures.update((p["process_id"], p) for p in self._source.procedures(new))
        return [self._procedures[i] for i in sorted(ids) if i in self._procedures]


def content_hash(sitting: records.Sitting) -> str:
    """What would be emitted, as a checksum: a report re-issued with the
    same words is not a change."""
    body = json.dumps([sitting.debates, sitting.speeches, sitting.votes],
                      ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def write_artifact(raw: dict, day: dt.date, sha256: str, data_dir: str) -> str:
    """The sitting as the API sent it, every language and word timing in it,
    one file per version with its checksum beside it."""
    folder = pathlib.Path(data_dir) / "sittings" / str(day)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sha256[:12]}.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        json.dump(raw, fh, ensure_ascii=False)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_name(f"{sha256[:12]}.manifest.json").write_text(json.dumps({
        "file": path.name, "sha256": digest, "content_sha256": sha256,
        "records": {name: len(rows) for name, rows in raw.items()}}), encoding="utf-8")
    return str(path)


def check(payloads: dict[str, list[dict]]) -> None:
    """Every payload against its schema, before anything is written: a batch
    that fails halfway leaves a hole in the log for its readers to wait on."""
    for label, rows in payloads.items():
        for payload in rows:
            validate(_EVENTS[label][0], 1, payload)


def emit(log: EventLog, payloads: dict[str, list[dict]]) -> None:
    """One batch, people and procedures before what refers to them."""
    with log.batch(uuid.uuid4(), producer=PRODUCER, chunk=200) as out:
        for label, (event, key) in _EVENTS.items():
            for payload in payloads.get(label, ()):
                out.upsert(event, iri=f"{ID}/{label}/{payload[key]}", domain=DOMAIN,
                           payload=payload)


class Loader:
    """Fetches, keeps, emits and records sittings."""

    def __init__(self, source: Parliament, store: SittingStore | None, log: EventLog | None,
                 data_dir: str | None) -> None:
        self._source, self._store, self._log = source, store, log
        self._data_dir = data_dir
        self._directory = Directory(source)
        self.totals: Counter = Counter()

    def replay(self, day: dt.date, path: str) -> None:
        """Emit a sitting again from its artifact, as this version of the
        loader reads it: nothing is downloaded but people and procedures."""
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            self._load(day, json.load(fh), keep=False)

    def sitting(self, day: dt.date, known_hash: str | None = None) -> None:
        """Load one sitting, unless the API has no speeches for it yet or it
        says what was already loaded."""
        self._load(day, self._source.sitting(day), known_hash)

    def _load(self, day: dt.date, raw: dict, known_hash: str | None = None, *,
              keep: bool = True) -> None:
        agenda = self._directory.procedures(records.agenda_process_ids(raw))
        sitting = records.parse_sitting(raw, records.documents_by_procedure(agenda))
        if not sitting.speeches:
            logger.info("%s: waiting, the API has no text yet", day)
            self.totals["waiting"] += 1
            return
        sha256 = content_hash(sitting)
        artifact = None
        if sha256 != known_hash:
            procedures = self._directory.procedures(sitting.process_ids)
            payloads = {
                "Politician": self._directory.politicians(sitting),
                "LegislativeProcedure": self._with_acts(procedures),
                "Debate": sitting.debates, "Speech": sitting.speeches,
                "ParliamentVote": sitting.votes}
            check(payloads)
            if self._data_dir and keep:
                artifact = write_artifact(raw, day, sha256, self._data_dir)
            if self._log:
                emit(self._log, payloads)
            self.totals.update({label: len(rows) for label, rows in payloads.items()})
        self.totals["unchanged" if sha256 == known_hash else "loaded"] += 1
        if self._store:
            self._store.save(
                day, loaded_at=dt.datetime.now(dt.timezone.utc), sha256=sha256,
                artifact=artifact, speeches=len(sitting.speeches), votes=len(sitting.votes),
                broken=len(raw.get("broken", ())),
                procedure_ids=sorted(sitting.process_ids))
        logger.info("%s: %d debates, %d speeches, %d votes (%d without a procedure)%s; "
                    "left out: %s", day, len(sitting.debates), len(sitting.speeches),
                    len(sitting.votes),
                    sum(1 for v in sitting.votes if not v.get("procedure_ids")),
                    ", unchanged" if sha256 == known_hash else "", dict(sitting.skipped))

    def _with_acts(self, procedures: list[dict]) -> list[dict]:
        acts = self._source.acts(p["process_id"] for p in procedures)
        return [records.parse_procedure(p, acts.get(p["process_id"])) for p in procedures]

    def refresh_procedures(self, ids: set[str]) -> None:
        """Emit procedures again, with the stage and the law they have now."""
        payloads = {"LegislativeProcedure": self._with_acts(self._directory.procedures(ids))}
        check(payloads)
        if self._log:
            emit(self._log, payloads)
        self.totals["LegislativeProcedure"] += len(payloads["LegislativeProcedure"])


def _arguments(argv) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", maxsplit=1)[0])
    parser.add_argument("--from", dest="start", type=dt.date.fromisoformat,
                        default=FIRST_SITTING, help="first sitting to consider")
    parser.add_argument("--to", dest="end", type=dt.date.fromisoformat, default=None,
                        help="last sitting to consider (default: today)")
    parser.add_argument("--refresh-procedures", action="store_true",
                        help="re-emit recent procedures instead of loading sittings")
    parser.add_argument("--replay", action="store_true",
                        help="emit loaded sittings again from their artifacts, after a change "
                             "in how they are read; --from and --to apply")
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch and parse, report, write and emit nothing")
    return parser.parse_args(argv)


def _each(days: Iterable[dt.date], load) -> int:
    """Load each sitting. One that fails does not stop the rest, and fails
    the run at the end."""
    failed = []
    for day in days:
        try:
            load(day)
        except _BAD_SITTING:
            logger.exception("%s: not loaded", day)
            failed.append(day)
    if failed:
        logger.error("not loaded, next run tries again: %s", ", ".join(map(str, failed)))
    return 1 if failed else 0


def run(args: argparse.Namespace, loader: Loader, source: Parliament,
        store: SittingStore | None) -> int:
    """Load what is due, or what the arguments ask for instead."""
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date()
    end = min(args.end or today, today)
    if args.refresh_procedures or args.replay:
        if store is None:
            raise SystemExit("reads the loaded sittings: not with --dry-run")
        if args.refresh_procedures:
            loader.refresh_procedures(
                store.procedure_ids(today - dt.timedelta(days=_REFRESH_DAYS)))
            return 0
        kept = {d: path for d, path in store.artifacts().items() if args.start <= d <= end}
        logger.info("%d sittings to replay", len(kept))
        status = _each(sorted(kept), lambda day: loader.replay(day, kept[day]))
        logger.info("done: %s", dict(loader.totals))
        return status
    if store:
        store.report_published(source.published_reports())
    listed = [day for year in range(args.start.year, end.year + 1)
              for day in source.sittings(year) if args.start <= day <= end]
    loaded = store.loaded() if store else {}
    days = due(listed, loaded, source.revised_reports(), now)
    logger.info("%d sittings listed, %d loaded, %d due", len(listed), len(loaded), len(days))
    status = _each(days, lambda day: loader.sitting(
        day, loaded[day].content_sha256 if day in loaded else None))
    logger.info("done: %s", dict(loader.totals))
    return status


def main(argv=None) -> int:
    """CLI entry point; returns the process exit code."""
    args = _arguments(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    source = Parliament()
    if args.dry_run:
        return run(args, Loader(source, None, None, None), source, None)
    store = SittingStore(os.environ["EVENTS_DATABASE_URL"])
    log = EventLog.from_env()
    data_dir = os.environ.get("PARLIAMENT_DATA_DIR", "/edgar-data/parliament")
    tallies.refresh()
    try:
        return run(args, Loader(source, store, log, data_dir), source, store)
    finally:
        log.close()


if __name__ == "__main__":
    sys.exit(main())
