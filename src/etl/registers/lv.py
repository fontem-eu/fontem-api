"""Latvia: the Register of Enterprises, whole (Zucman Z2, gitops#767).

OpenSanctions republishes the register (``lv_business_register``) in
FollowTheMoney; this loads all of it, monthly:

- every **company**, foreign owners named only by name included. Identity
  goes through the consolidator's /resolve as in load_ftm, and an
  unresolved company gets load_ftm's id (register number, else VAT, else
  name), so the 22.5k companies Z1 already put in the graph keep theirs.
  Sole traders (Individuālais komersants, farms ...) are companies the
  register marks so: ``entity_kind`` SOLE_PROPRIETOR;
- every **person** the register names -- owners, board members -- as a
  :Person (the owner's decision of 2026-11-25), keyed by the register
  record. Latvia publishes the personal code masked ("ddmmyy-*****"); it is
  kept as published;
- every **link**: a person or a company owns shares in a company (OWNS),
  directs it (a person: DIRECTS) or sits on its board (a company:
  DIRECTOR_OF). Company links keep load_ftm's ids.

Cached (``registers.common``): an export already loaded in this environment
is not read again, an unchanged record is neither resolved nor emitted.

Usage:
    python -m src.etl.registers.lv                 # current export, changes only
    python -m src.etl.registers.lv --slice 2000    # shared: a representative slice
    python -m src.etl.registers.lv --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import pathlib
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Callable

from src.etl import gmr_id
from src.etl.data_description import DataDescription
from src.etl.load_ftm import (
    EDGES,
    PROFILES,
    company_payload,
    edge_iri,
    edge_properties,
    mint,
    org_from_entity,
    resolve_org,
    vat_hint,
)
from src.etl.registers import common
from src.services.location_service import LocationService

logger = logging.getLogger(__name__)

#: The run's one-line outcome; src.etl._run_wrapper copies it into etl_run.
LAST_SUMMARY: str | None = None

DATASET = "lv_business_register"
COUNTRY = "LVA"
PROFILE = PROFILES[DATASET]
_IRI = "http://data.fontem.eu/id/"

#: What a record is to this loader.
PERSON, ORG, LINK, OTHER = "person", "org", "link", "other"
_ORG_SCHEMATA = frozenset({"Company", "Organization", "LegalEntity", "PublicBody"})

#: A link's predicate by schema and by what kind of record its source is.
_PREDICATE = {
    ("Ownership", ORG): "owns", ("Ownership", PERSON): "owns",
    ("Directorship", ORG): "directorOf", ("Directorship", PERSON): "directs",
    ("Representation", ORG): "representativeOf", ("Representation", PERSON): "representativeOf",
    ("Control", ORG): "controls", ("Control", PERSON): "controls",
}

DESCRIPTION = DataDescription(
    producer="register_lv",
    label="Latvian Register of Enterprises: companies, their owners and boards",
    theme="corporate",
    summary=("Every company in the Latvian Register of Enterprises, the people and "
             "companies that own its shares or sit on its board, and since when."),
    entities=("Company", "Person"),
    coverage=(
        "The whole register as OpenSanctions republishes it: about 495,000 companies "
        "(sole traders and farms included, marked as sole proprietors), 379,000 people "
        "and 670,000 ownership and board links. People are named as the register names "
        "them; the personal code is published masked (birth date only). Shareholdings "
        "carry the share count and value, not a percentage. Refreshed monthly; ended "
        "stakes and board seats may show until the register drops them."
    ),
    upstream="OpenSanctions, republishing the Register of Enterprises of the Republic of Latvia",
    update_freq="monthly",
    answers=(
        "Who owns a Latvian company, and how many shares",
        "Who sits on the board of a Latvian company, and since when",
        "Which Latvian companies a person owns or directs",
        "Which companies a company owns in Latvia, including foreign parents",
        "The register number of a Latvian company",
    ),
    use=("Latvia's register, monthly: companies are matched to the ones already in the "
         "graph by register number, VAT, LEI or exact name; people and links are loaded "
         "as the register states them."),
    references=(
        {
            "name": "Latvian Register of Enterprises, via OpenSanctions (lv_business_register)",
            "publisher": "Register of Enterprises of the Republic of Latvia",
            "maintainer": "OpenSanctions",
            "url": "https://www.opensanctions.org/datasets/lv_business_register/",
            "licence": "CC BY-NC 4.0 (OpenSanctions)",
            "licence_url": "https://www.opensanctions.org/licensing/",
        },
    ),
)


# ── records ──────────────────────────────────────────────────────────


def _first(props: dict, key: str) -> str | None:
    for value in props.get(key) or ():
        value = str(value).strip()
        if value:
            return value
    return None


#: What a record must carry to be known by: a company's name or identifier,
#: a person's name. /resolve refuses a company with none (400: it stopped
#: prod's first load twice on 2026-12-03), and a nameless person is no person
#: anyone can look up. Such records are skipped, and so are their links.
_COMPANY_KEYS = ("name", "leiCode", "vatCode", "registrationNumber")
_PERSON_KEYS = ("name", "firstName", "lastName")


def _carries(props: dict, keys: tuple[str, ...]) -> bool:
    return any(_first(props, k) for k in keys)


def classify(record: dict) -> tuple[str, bool]:
    """(kind, sole trader?) of one FtM record; OTHER for one with nothing to
    be known by."""
    schema = record.get("schema")
    props = record.get("properties") or {}
    if schema == "Person":
        return (PERSON if _carries(props, _PERSON_KEYS) else OTHER), False
    if schema in _ORG_SCHEMATA:
        if not _carries(props, _COMPANY_KEYS):
            return OTHER, False
        forms = props.get("legalForm") or ()
        return ORG, any(f in PROFILE.person_forms for f in forms)
    if schema in EDGES:
        return LINK, False
    return OTHER, False


def _alpha3(raw: str | None) -> str | None:
    return LocationService.to_alpha3(raw) if raw else None


def _birth_date(raw: str | None) -> str | None:
    """As precise as the register gives it, and only in ISO form."""
    if raw and len(raw) in (4, 7, 10) and raw[:4].isdigit():
        return raw
    return None


def person_payload(record: dict) -> dict:
    """UpsertPerson for a person the register names."""
    from fontem_event_schemas import builders  # pylint: disable=import-outside-toplevel
    props = record.get("properties") or {}
    first, last = _first(props, "firstName"), _first(props, "lastName")
    name = _first(props, "name") or " ".join(p for p in (first, last) if p)
    names = [n for n in props.get("name") or () if n and n != name]
    return builders.upsert_person(
        gmr_id=gmr_id.from_ftm(DATASET, record["id"]), name=name,
        first_name=first, last_name=last,
        aliases=names + [a for a in props.get("alias") or () if a],
        nationality=_alpha3(_first(props, "nationality")),
        country=_alpha3(_first(props, "country")),
        birth_date=_birth_date(_first(props, "birthDate")),
        id_number=_first(props, "idNumber"),
        source_dataset=DATASET, ftm_id=record["id"])


def mint_company(record: dict) -> tuple[str, str]:
    """load_ftm's id for a company the graph does not hold yet."""
    return mint(org_from_entity(record, PROFILE))


def company_upsert(record: dict, gid: str, sole_trader: bool) -> dict:
    """UpsertCompany for a company this loader minted."""
    payload = company_payload(org_from_entity(record, PROFILE), gid)
    if sole_trader:
        payload["entity_kind"] = "SOLE_PROPRIETOR"
    return payload


@dataclass(frozen=True)
class Link:
    """One relationship the register states, ready to emit."""

    iri: str
    payload: dict


def _link(record: dict, src: str, dst: str, known: tuple[dict, dict], shared: dict) -> Link:
    """The relationship one interval states from ``src`` to ``dst``;
    ``known`` is (ids, kinds) of the records loaded."""
    ids, kinds = known
    from fontem_event_schemas import builders  # pylint: disable=import-outside-toplevel
    props = record.get("properties") or {}
    end = _first(props, "endDate")
    predicate = _PREDICATE[(record["schema"], kinds[src])]
    label = "Person" if kinds[src] == PERSON else "Company"
    edge_props = {**shared, "source_dataset": DATASET, "ftm_id": record["id"]}
    if predicate == "directs":
        edge_props["current"] = end is None
    return Link(
        iri=edge_iri(ids[src], predicate, ids[dst]),
        payload=builders.upsert_relationship(
            src_iri=f"{_IRI}{label}/{ids[src]}", dst_iri=f"{_IRI}Company/{ids[dst]}",
            predicate=predicate, properties=edge_props,
            valid_from=_first(props, "startDate") or _first(props, "date"),
            valid_to=end))


def links(record: dict, ids: dict[str, str], kinds: dict[str, str]) -> list[Link]:
    """The relationships one FtM interval states between two loaded records."""
    schema = record["schema"]
    src_key, dst_key, _ = EDGES[schema]
    props = record.get("properties") or {}
    srcs, dsts = props.get(src_key) or [], props.get(dst_key) or []
    shared = edge_properties(props, schema, max(len(srcs), len(dsts)))
    return [_link(record, src, dst, (ids, kinds), shared)
            for src in srcs for dst in dsts
            if src != dst and src in ids and dst in ids and kinds.get(dst) == ORG]


# ── a run ────────────────────────────────────────────────────────────

#: emit(event_type, iri, payload)
Emit = Callable[[str, str, dict], None]
#: resolve(org record) -> (gmr_id, tier) of an existing company, or None
Resolve = Callable[[dict], "tuple[str, str] | None"]


def _slice(path: pathlib.Path, kinds: dict[str, str], companies: int) -> set[str]:
    """The records a slice keeps: the first ``companies`` companies that a
    link touches, every link touching one, and every record those reach."""
    seeds: list[str] = []
    for record in common.read_entities(path):
        if classify(record)[0] != LINK or len(seeds) >= companies:
            continue
        src_key, dst_key, _ = EDGES[record["schema"]]
        for end in (record["properties"].get(dst_key) or []):
            if kinds.get(end) == ORG and end not in seeds and len(seeds) < companies:
                seeds.append(end)
    keep: set[str] = set(seeds)
    for record in common.read_entities(path):
        if classify(record)[0] != LINK:
            continue
        src_key, dst_key, _ = EDGES[record["schema"]]
        props = record["properties"]
        if any(d in seeds for d in props.get(dst_key) or []):
            keep.update(props.get(src_key) or [])
            keep.update(props.get(dst_key) or [])
            keep.add(record["id"])
    return keep


class _Run:  # pylint: disable=too-few-public-methods
    """One pass over an export, with its counts."""

    def __init__(self, state: common.State, resolve: Resolve, emit: Emit,
                 checkpoint: Callable[[], None]):
        self.state, self.resolve, self.emit = state, resolve, emit
        # Called after a batch's events and before the cache remembers the
        # batch: the cache never says "loaded" for events that did not land.
        self.checkpoint = checkpoint
        self.ids: dict[str, str] = {}
        self.counts = {"companies_new": 0, "companies_matched": 0, "companies_changed": 0,
                       "persons_new": 0, "persons_changed": 0, "links_new": 0,
                       "links_changed": 0, "unchanged": 0}

    def entities(self, batch: list[dict]) -> None:
        """Resolve, mint and emit what is new or changed in a batch."""
        by_id = {r["id"]: r for r in batch}
        todo = common.plan(self.state, DATASET, "entity",
                           [(r["id"], common.content_hash(r)) for r in batch])
        self.ids.update(todo.unchanged)
        self.counts["unchanged"] += len(todo.unchanged)
        remember = []
        for rid, gid in todo.changed.items():
            record = by_id[rid]
            self.ids[rid] = gid
            kind, sole = classify(record)
            if kind == PERSON:
                self.emit("UpsertPerson", f"{_IRI}Person/{gid}", person_payload(record))
                self.counts["persons_changed"] += 1
            elif mint_company(record)[0] == gid:   # ours: a matched company is not overwritten
                self.emit("UpsertCompany", f"{_IRI}Company/{gid}",
                          company_upsert(record, gid, sole))
                self.counts["companies_changed"] += 1
            remember.append((rid, common.content_hash(record), gid))
        for rid in todo.new:
            record = by_id[rid]
            kind, sole = classify(record)
            if kind == PERSON:
                payload = person_payload(record)
                gid = payload["gmr_id"]
                self.emit("UpsertPerson", f"{_IRI}Person/{gid}", payload)
                self.counts["persons_new"] += 1
            else:
                found = self.resolve(record)
                if found is not None:
                    gid = found[0]
                    self.counts["companies_matched"] += 1
                else:
                    gid = mint_company(record)[0]
                    self.emit("UpsertCompany", f"{_IRI}Company/{gid}",
                              company_upsert(record, gid, sole))
                    self.counts["companies_new"] += 1
            self.ids[rid] = gid
            remember.append((rid, common.content_hash(record), gid))
        self.checkpoint()
        self.state.remember(DATASET, "entity", remember)

    def links(self, batch: list[dict], kinds: dict[str, str]) -> None:
        """Emit the new or changed relationships a batch of intervals states."""
        out = [link for record in batch for link in links(record, self.ids, kinds)]
        digests = {link.iri: hashlib.sha1(json.dumps(link.payload, sort_keys=True,
                                                     default=str).encode()).hexdigest()
                   for link in out}
        todo = common.plan(self.state, DATASET, "link", list(digests.items()))
        self.counts["unchanged"] += len(todo.unchanged)
        emitted = set(todo.new) | set(todo.changed)
        for link in out:
            if link.iri in emitted:
                self.emit("UpsertRelationship", link.iri, link.payload)
                emitted.discard(link.iri)
        self.counts["links_new"] += len(todo.new)
        self.counts["links_changed"] += len(todo.changed)
        self.checkpoint()
        self.state.remember(DATASET, "link", [(iri, digests[iri], "") for iri in
                                              list(todo.new) + list(todo.changed)])


def _kinds(path: pathlib.Path) -> tuple[dict[str, str], int]:
    """Every person and company id in the export, by kind, and how many
    person or company records were skipped for carrying nothing to know
    them by."""
    kinds: dict[str, str] = {}
    nameless = 0
    for record in common.read_entities(path):
        kind, _ = classify(record)
        if kind in (PERSON, ORG):
            kinds[record["id"]] = kind
        elif record.get("schema") == "Person" or record.get("schema") in _ORG_SCHEMATA:
            nameless += 1
    return kinds, nameless


def _pass(path: pathlib.Path, run: "_Run", kinds: dict[str, str], keep: set[str] | None,
          batch: int) -> None:
    """Companies and people first (links need their ids), then the links."""
    wanted = (r for r in common.read_entities(path)
              if r["id"] in kinds and (keep is None or r["id"] in keep))
    for chunk in common.batched(wanted, batch):
        run.entities(chunk)
    intervals = (r for r in common.read_entities(path)
                 if classify(r)[0] == LINK and (keep is None or r["id"] in keep))
    for chunk in common.batched(intervals, batch):
        run.links(chunk, kinds)


# Keyword-only, each a separate concern (where state lives, how companies are
# resolved, where events go, and three run options); a bundle would only
# rename them at every call site.
def load(  # pylint: disable=too-many-arguments
        path: pathlib.Path, version: str, *, state: common.State, resolve: Resolve,
        emit: Emit, force: bool = False, slice_companies: int | None = None,
        batch: int = 1000, checkpoint: Callable[[], None] | None = None) -> dict:
    """Load one export of the register: companies and people, then links.
    ``checkpoint`` commits what a batch emitted, before the cache keeps it."""
    if not force and state.last_version(DATASET) == version:
        logger.info("%s %s already loaded here: nothing to do", DATASET, version)
        return {"version": version, "unchanged_version": True}
    kinds, nameless = _kinds(path)
    keep = _slice(path, kinds, slice_companies) if slice_companies else None
    run = _Run(state, resolve, emit, checkpoint or (lambda: None))
    _pass(path, run, kinds, keep, batch)
    summary = {"version": version, **run.counts, "skipped_nameless": nameless}
    state.set_version(DATASET, version, summary)
    logger.info("%s %s: %s", DATASET, version, summary)
    global LAST_SUMMARY  # pylint: disable=global-statement
    LAST_SUMMARY = ", ".join(f"{k} {v}" for k, v in summary.items())
    return summary


# ── wiring ───────────────────────────────────────────────────────────


#: A failed /resolve is asked again this many times in all, this far apart,
#: before the run stops (it never mints an id blind).
RESOLVE_ATTEMPTS = 3
RESOLVE_RETRY_SECONDS = 2.0


class ResolverDown(RuntimeError):
    """/resolve did not answer: stop rather than mint ids blind."""


def consolidator_resolver(client) -> Resolve:
    """load_ftm's resolution (LEI, VAT, register number, exact name; the
    VAT a register number implies), as the loader's Resolve."""
    def resolve(record: dict):
        org = org_from_entity(record, PROFILE)
        for attempt in range(RESOLVE_ATTEMPTS):
            found = resolve_org(org, client=client, derived_vat=vat_hint(org, PROFILE))
            if not found.tier.endswith("_unresolved"):
                return None if found.created else (found.gmr_id, found.tier)
            if attempt + 1 < RESOLVE_ATTEMPTS:
                time.sleep(RESOLVE_RETRY_SECONDS)
        raise ResolverDown(f"/resolve failed for {record['id']}")
    return resolve


class _Committer:
    """One EventLog transaction per loader batch.

    An EventLog batch is one transaction: what a whole run emitted landed at
    its end, or not at all, while the cache had already remembered every
    batch -- a run that died part-way left records marked loaded whose
    events had rolled back, and the next run would never emit them. Here
    each loader batch commits at its checkpoint, before the cache keeps it,
    and the sinks see the load as it goes, which is also what makes
    ``pace`` mean anything."""

    def __init__(self, log, pace: float | None):
        self._log, self._pace = log, pace
        self._open = None
        self._batch = None
        self._sent, self._t0 = 0, time.time()

    def emit(self, event_type: str, iri: str, payload: dict) -> None:
        """Emit into the open transaction, at most ``pace`` events a second."""
        if self._batch is None:
            self._open = self._log.batch(uuid.uuid4(), producer="register_lv", chunk=1000)
            self._batch = self._open.__enter__()  # pylint: disable=unnecessary-dunder-call
        domain = "person" if event_type == "UpsertPerson" else "company"
        self._batch.upsert(event_type, iri=iri, domain=domain, payload=payload)
        self._sent += 1
        if self._pace and self._sent % 1000 == 0:
            ahead = self._sent / self._pace - (time.time() - self._t0)
            if ahead > 0:
                time.sleep(ahead)

    def checkpoint(self) -> None:
        """Commit what was emitted since the last checkpoint."""
        if self._open is not None:
            opened, self._open, self._batch = self._open, None, None
            opened.__exit__(None, None, None)

    def abort(self) -> None:
        """Roll back what was emitted since the last checkpoint."""
        if self._open is not None:
            opened, self._open, self._batch = self._open, None, None
            failure = RuntimeError("register load aborted")
            opened.__exit__(RuntimeError, failure, None)


class _ReadOnly:
    """A state a dry run reads but never writes."""

    def __init__(self, inner):
        self._inner = inner

    def last_version(self, dataset):
        return self._inner.last_version(dataset)

    def seen(self, dataset, kind, keys):
        return self._inner.seen(dataset, kind, keys)

    def set_version(self, *_):
        return None

    def remember(self, *_):
        return None


def _arguments(argv) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Load Latvia's Register of Enterprises")
    parser.add_argument("--cache-dir", type=pathlib.Path,
                        default=pathlib.Path(os.environ.get("REGISTERS_CACHE",
                                                            "/var/tmp/scratch/registers")))
    parser.add_argument("--file", type=pathlib.Path,
                        help="a local export instead of the current one")
    parser.add_argument("--force", action="store_true", help="read an export already loaded here")
    parser.add_argument("--slice", type=int, dest="slice_companies",
                        help="non-prod: only the first N linked companies and what they touch")
    parser.add_argument("--pace", type=float, help="at most this many events a second")
    parser.add_argument("--dry-run", action="store_true",
                        help="count, emit nothing, write no state")
    return parser.parse_args(argv)


def _export(args, state, client) -> tuple[pathlib.Path, str] | None:
    """The file and version to load, or None when this export is loaded."""
    if args.file:
        return args.file, f"file:{args.file.stat().st_mtime_ns}"
    export = common.dataset_version(DATASET, client)
    if not args.force and state.last_version(DATASET) == export.version:
        logger.info("%s %s already loaded here: nothing to do", DATASET, export.version)
        return None
    return common.fetch(export, args.cache_dir, client), export.version


def _emit_for_real(args, state, resolve, path, version) -> int:
    from fontem_events import EventLog  # pylint: disable=import-outside-toplevel
    log = EventLog.from_env()
    committer = _Committer(log, args.pace)
    try:
        load(path, version, state=state, resolve=resolve, emit=committer.emit,
             checkpoint=committer.checkpoint, force=args.force,
             slice_companies=args.slice_companies)
        committer.checkpoint()
    except ResolverDown as exc:
        committer.abort()
        logger.error("%s; what committed stays, the next run carries on from there", exc)
        return 1
    except BaseException:
        committer.abort()
        raise
    finally:
        log.close()
    return 0


def main(argv=None) -> int:
    """CLI entry point (the CronJob runs it through src.etl._run_wrapper)."""
    import httpx  # pylint: disable=import-outside-toplevel
    from src.etl._http import HTTP_HEADERS  # pylint: disable=import-outside-toplevel
    args = _arguments(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    dsn = os.environ["EVENTS_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    state = common.PgState(dsn)
    try:
        with httpx.Client(timeout=httpx.Timeout(60, read=300), headers=HTTP_HEADERS) as client:
            found = _export(args, state, client)
            if found is None:
                return 0
            path, version = found
            resolve = consolidator_resolver(client)
            if not args.dry_run:
                return _emit_for_real(args, state, resolve, path, version)
            counted = {"n": 0}
            summary = load(path, version, state=_ReadOnly(state), resolve=resolve,
                           emit=lambda *_: counted.__setitem__("n", counted["n"] + 1),
                           force=True, slice_companies=args.slice_companies)
            logger.info("dry run: %d events would be emitted; %s", counted["n"], summary)
            return 0
    finally:
        state.close()


if __name__ == "__main__":
    sys.exit(main())
