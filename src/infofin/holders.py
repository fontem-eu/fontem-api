"""Who owns a French listed company, from its annual reports' tables, into the graph.

The owner's rules (2026-12-25):

- each company an owners' table names becomes its own record: a :Company
  keyed by the issuer and the holder's name (``holder_key``: case, accents,
  dots and a trailing legal form aside), with an ``owns`` edge to the issuer
  that carries every stake the reports give (``stakes``, JSON: date,
  shares, votes and both percentages, file and page), the latest one and
  the groups a table counts it in (``groups``: "Famille X", "Concert Y").
  The consolidator links a record to the company it is (SAME_AS), or leaves
  it alone; nothing here matches names;
- persons and families are flagged in the tables (``infofin.shareholder.party``,
  info-financiere-parser) and never go to the graph: identifying people takes
  more than the graph knows of them;
- a name whose words show neither ("COVEA", "Billaud") stays in SQL for now.

``current``: the holder is named in the latest table its issuer's reports
give; a table leaves out small holders, so an older stake is not an ended one.

``infofin.holder_emitted`` remembers what was emitted: a record that changed
is emitted again, one no table names any more (its issuer's link moved, its
name reads as a person's since a new parser) is taken back, its edge then
its node (RetractRelationship, RetractMintedEntity: the sink keeps a node
something else holds).
"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

import psycopg
from fontem_event_schemas import builders

from src.amf.graph import holder_key
from src.etl import gmr_id
from src.etl.load_ftm import edge_iri

DATASET = "fr-info-financiere"
#: The prefix of the graph's entity IRIs: identifiers, never fetched.
IRI = "http://data.fontem.eu/id/"  # NOSONAR
COMPANY = "company"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS infofin.holder_emitted (
    company     text NOT NULL,
    holder_key  text NOT NULL,
    holder      text NOT NULL,
    digest      text NOT NULL,
    emitted_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (company, holder_key)
);
COMMENT ON TABLE infofin.holder_emitted IS
    'The holder records emitted to the graph (src/infofin/holders.py): one a company holder of '
    'an issuer (company), its minted id (holder) and what was said (digest).';
"""

#: Every company holder's stakes, by issuer and date.
_STAKES = """
SELECT company, name, as_of::text, year_only, shares, pct_capital, votes, pct_votes, file, page, grp
FROM infofin.company_shareholder
WHERE kind = 'holder' AND party = %s
ORDER BY company, as_of, name
"""
#: The date of each issuer's latest table.
_LATEST = """
SELECT company, max(as_of)::text FROM infofin.company_shareholder GROUP BY company
"""


@dataclass(frozen=True)
class Stake:  # pylint: disable=too-many-instance-attributes
    """What one table says a holder holds: the table's figures, where it is."""

    as_of: str
    year_only: bool
    shares: float | None
    pct_capital: float | None
    votes: float | None
    pct_votes: float | None
    file: str
    page: int


@dataclass
class Record:
    """A company holder of an issuer: its names as printed, its stakes by date."""

    company: str
    key: str
    names: list[str] = field(default_factory=list)
    stakes: list[Stake] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)

    @property
    def gmr_id(self) -> str:
        """Its minted id: the issuer and the holder's key."""
        return holder_id(self.company, self.key)

    @property
    def name(self) -> str:
        """The name the latest table prints."""
        return self.names[-1]


def holder_id(company: str, key: str) -> str:
    """A holder record's id."""
    return gmr_id.from_ftm(DATASET, f"holder:{company}|{key}")


def ensure_schema(conn: psycopg.Connection) -> None:
    """Create ``infofin.holder_emitted`` (idempotent)."""
    with conn.transaction():
        conn.execute(SCHEMA_SQL)


def _number(value) -> float | None:
    return None if value is None else float(value)


def records(rows: Iterable[tuple]) -> dict[tuple[str, str], Record]:
    """{(issuer, key): record} of _STAKES' rows: one stake a date, the names in order, the
    groups the tables count it in ("Famille X", "Concert Y")."""
    out: dict[tuple[str, str], Record] = {}
    for company, name, as_of, year_only, shares, pct_capital, votes, pct_votes, file, page, \
            grp in rows:
        key = holder_key(name)
        record = out.setdefault((company, key), Record(company, key))
        if grp and grp not in record.groups:
            record.groups.append(grp)
        if name not in record.names:
            record.names.append(name)
        else:  # the latest spelling last
            record.names.append(record.names.pop(record.names.index(name)))
        if record.stakes and record.stakes[-1].as_of == as_of:
            continue  # one name spelt two ways in one table: the first
        record.stakes.append(Stake(as_of, year_only, _number(shares), _number(pct_capital),
                                   _number(votes), _number(pct_votes), file, page))
    return out


def company_event(record: Record) -> tuple[str, dict]:
    """The holder's UpsertCompany: its name, and its other spellings."""
    aliases = [name for name in record.names[:-1] if name != record.name]
    payload = builders.upsert_company(gmr_id=record.gmr_id, name=record.name,
                                      identity={"aliases": aliases} if aliases else None)
    return f"{IRI}Company/{record.gmr_id}", payload


def edge_event(record: Record, latest: str | None) -> tuple[str, dict]:
    """The ``owns`` edge from the holder to its issuer, every stake on it."""
    last = record.stakes[-1]
    stakes = [{k: v for k, v in vars(s).items() if v is not None} for s in record.stakes]
    props = {"shares": last.shares, "votes": last.votes, "pct_capital": last.pct_capital,
             "pct_votes": last.pct_votes, "as_of": last.as_of, "year_only": last.year_only,
             "file": last.file, "page": last.page, "current": last.as_of == latest,
             "as_of_dates": [s.as_of for s in record.stakes], "groups": record.groups or None,
             "stakes": json.dumps(stakes, sort_keys=True), "source_dataset": DATASET}
    payload = builders.upsert_relationship(
        src_iri=f"{IRI}Company/{record.gmr_id}", dst_iri=f"{IRI}Company/{record.company}",
        predicate="owns", properties={k: v for k, v in props.items() if v is not None},
        valid_from=record.stakes[0].as_of)
    return edge_iri(record.gmr_id, "owns", record.company), payload


def take_back(company: str, holder: str) -> list[tuple[str, str, dict]]:
    """The events that take a record back: its edge, then its node."""
    src, dst = f"{IRI}Company/{holder}", f"{IRI}Company/{company}"
    return [("RetractRelationship", edge_iri(holder, "owns", company),
             builders.retract_relationship(src_iri=src, dst_iri=dst, predicate="owns",
                                           source_dataset=DATASET)),
            ("RetractMintedEntity", src,
             builders.retract_minted_entity(entity_iri=src, source_dataset=DATASET))]


def digest(events: list[tuple[str, str, dict]]) -> str:
    """What a record's events say, hashed."""
    return hashlib.sha256(json.dumps([e[2] for e in events], sort_keys=True,
                                     default=str).encode()).hexdigest()


@dataclass(frozen=True)
class Plan:
    """What a run emits and takes back, and the ledger rows it writes and deletes."""

    events: list[tuple[str, str, dict]]
    kept: list[tuple[str, str, str, str]]
    gone: list[tuple[str, str]]


def plan(conn: psycopg.Connection) -> Plan:
    """The events of every record that changed, and of every one no table names any more."""
    wanted = records(conn.execute(_STAKES, (COMPANY,)))
    latest = dict(conn.execute(_LATEST).fetchall())
    told = {(c, k): (h, d) for c, k, h, d in conn.execute(
        "SELECT company, holder_key, holder, digest FROM infofin.holder_emitted")}
    events, kept, gone = [], [], []
    for (company, key), record in sorted(wanted.items()):
        said = [("UpsertCompany", *company_event(record)),
                ("UpsertRelationship", *edge_event(record, latest.get(company)))]
        dig = digest(said)
        if told.get((company, key), (None, None))[1] != dig:
            events += said
            kept.append((company, key, record.gmr_id, dig))
    for (company, key), (holder, _) in sorted(told.items()):
        if (company, key) not in wanted:
            events += take_back(company, holder)
            gone.append((company, key))
    return Plan(events, kept, gone)


def record_emitted(conn: psycopg.Connection, done: Plan) -> None:
    """Note what a run emitted and took back."""
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO infofin.holder_emitted (company, holder_key, holder, digest) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (company, holder_key) DO UPDATE SET "
            "holder = excluded.holder, digest = excluded.digest, emitted_at = now()", done.kept)
        cur.executemany("DELETE FROM infofin.holder_emitted WHERE company = %s AND holder_key = %s",
                        done.gone)


def send(log, events: list[tuple[str, str, dict]], *, producer: str, batch: int = 2000) -> None:
    """Emit the events in batches, in order: a node before its edge, an edge before its node
    is taken back."""
    for i in range(0, len(events), batch):
        with log.batch(uuid.uuid4(), producer=producer) as emit:
            for kind, iri, payload in events[i:i + batch]:
                emit.upsert(kind, iri=iri, domain="company", payload=payload)


def counted(done: Plan) -> dict[str, int]:
    """How many records a run emitted and took back, and how many events."""
    kinds = defaultdict(int)
    for kind, _, _ in done.events:
        kinds[kind] += 1
    return {"holders emitted": len(done.kept), "holders taken back": len(done.gone), **kinds}
