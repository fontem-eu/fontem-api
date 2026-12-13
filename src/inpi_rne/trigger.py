"""The trigger: a French company whose SIREN the graph has just learnt.

Looked up in the register, with the rules of ``record`` and ``graph``. How a
task ends:

    loaded        told: its officers, partners and what the graph lacked
    no officers   in the register, which names nobody for it
    absent        not in the register (a public body, an association, a typo)
    withheld      may not be republished; nothing is said
    sole trader   a person's own trade: told only with a DECP contract, and
                  then only its activity and dates
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Iterable, Iterator

from neo4j import READ_ACCESS, GraphDatabase

from src.inpi_rne import graph
from src.inpi_rne.record import LEGAL_PERSON, Record, newest
from src.inpi_rne.stock import Stock
from src.triggers.model import Done, Event, Failed, Step, Subject, Task, Trigger

#: Companies told in one transaction.
STEP = 500

_SEED = """
MATCH (c:Company) WHERE c.country = 'FRA' AND (c.vat IS NOT NULL OR c.registered_as IS NOT NULL)
RETURN c.gmr_id AS gmr_id, c.vat AS vat, c.registered_as AS registered_as, c.lei AS lei
"""

_FACTS = """
UNWIND $ids AS id MATCH (c:Company {gmr_id: id})
RETURN id, c {.name, .activity_code, .entity_creation_date, .struck_off_date, .city, .postal_code,
              .share_capital, .share_capital_currency} AS facts,
       EXISTS { (c)<-[:AWARDED_TO]-(:Contract {source: 'decp-fr'}) } AS decp,
       [(o)-[r:OWNS]->(c) WHERE coalesce(r.source_dataset, '') <> $dataset
        | coalesce(o.gmr_id, o.authority_id)] AS owners
"""

#: The company of a SIREN: the record with a LEI before the others.
_COMPANIES = """
MATCH (c:Company) WHERE c.registered_as IN $sirens AND c.country = 'FRA'
WITH c ORDER BY c.lei IS NULL, c.gmr_id
RETURN c.registered_as AS siren, collect(c.gmr_id)[0] AS gmr_id
"""


def valid_siren(digits: str) -> bool:
    """Nine digits whose check digit agrees (Luhn)."""
    if not re.fullmatch(r"\d{9}", digits) or not int(digits):
        return False
    doubled = (int(d) * (2 if i % 2 else 1) for i, d in enumerate(digits))
    return sum(d - 9 if d > 9 else d for d in doubled) % 10 == 0


def siren_of(payload: dict[str, Any]) -> str | None:
    """The SIREN a company's numbers give: its French VAT number holds it,
    and a French register number is it, or a SIRET that begins with it."""
    vat = re.sub(r"\s", "", str(payload.get("vat") or "")).upper()
    if re.fullmatch(r"FR[0-9A-Z]{2}\d{9}", vat) and valid_siren(vat[4:]):
        return vat[4:]
    if payload.get("country") != "FRA":
        return None
    digits = re.sub(r"\D", "", str(payload.get("registered_as") or ""))
    return digits[:9] if len(digits) in (9, 14) and valid_siren(digits[:9]) else None


class GraphReader:
    """What the run asks the graph."""

    def __init__(self) -> None:
        self._driver = GraphDatabase.driver(
            os.environ["NEO4J_URI"],
            auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]))

    def _read(self, query: str, **params: Any) -> list[dict]:
        with self._driver.session(default_access_mode=READ_ACCESS) as session:
            return [dict(r) for r in session.run(query, **params)]

    def french_companies(self) -> list[dict]:
        return self._read(_SEED)

    def facts(self, ids: list[str]) -> list[dict]:
        return self._read(_FACTS, ids=ids, dataset=graph.DATASET)

    def companies(self, sirens: list[str]) -> dict[str, str]:
        return {r["siren"]: r["gmr_id"] for r in self._read(_COMPANIES, sirens=sirens)}


class InpiRegister(Trigger):
    """See the module."""

    name = "inpi-rne"
    events = frozenset({"UpsertCompany"})
    producer = "register_fr"

    def __init__(self, stock: Stock | None = None, reader: GraphReader | None = None) -> None:
        self._stock, self._reader = stock, reader

    @property
    def stock(self) -> Stock:
        self._stock = self._stock or Stock.newest()
        return self._stock

    @property
    def reader(self) -> GraphReader:
        self._reader = self._reader or GraphReader()
        return self._reader

    def version(self) -> str:
        return f"{self.stock.edition}/{graph.MAPPING}"

    def subject(self, payload: dict[str, Any]) -> Subject | None:
        siren = siren_of(payload)
        return Subject(siren, {"gmr_id": payload["gmr_id"]}) if siren else None

    def seed(self) -> Iterable[Subject]:
        """Every French company with a number. Where several records share
        one, the officers go to the one with a LEI; the page reads them as
        one company (SAME_AS)."""
        rows = sorted(self.reader.french_companies(), key=lambda r: (r["lei"] is None, r["gmr_id"]))
        found: dict[str, Subject] = {}
        for row in rows:
            subject = self.subject({**row, "country": "FRA"})
            if subject:
                found.setdefault(subject.key, subject)
        return list(found.values())

    # ── a run ────────────────────────────────────────────────────────

    def run(self, tasks: list[Task]) -> Iterator[Step]:
        by_siren = {int(t.key): t for t in tasks}
        where = self.stock.locate(by_siren)
        hidden = self.stock.hidden(where)
        nothing = {s: "withheld" if s in hidden else "absent"
                   for s in by_siren if s in hidden or s not in where}
        yield from self._nothing_to_say(nothing, by_siren)
        batch: list[tuple[Task, Record]] = []
        wanted = {s: files for s, files in where.items() if s not in hidden}
        for siren, raws in self.stock.records(wanted):
            record = newest(raws)
            if record is None:
                yield Step(ended=[Failed(f"{siren:09d}", "the index named a file without it")])
                continue
            batch.append((by_siren[siren], record))
            if len(batch) >= STEP:
                yield self._tell(batch)
                batch = []
        if batch:
            yield self._tell(batch)

    @staticmethod
    def _nothing_to_say(outcomes: dict[int, str], by_siren: dict[int, Task]) -> Iterator[Step]:
        """Tasks that end without a record, taking back what an earlier
        edition of the register let us say."""
        step = Step()
        for siren, outcome in outcomes.items():
            task = by_siren[siren]
            step.events += graph.take_back((task.result or {}).get("edges") or {})
            step.ended.append(Done(task.key, outcome))
            if len(step.ended) >= STEP * 10:
                yield step
                step = Step()
        if step.ended:
            yield step

    def _tell(self, batch: list[tuple[Task, Record]]) -> Step:
        known, with_decp = self._known(batch)
        step, sent = Step(), set()
        for task, record in batch:
            gid = task.data["gmr_id"]
            if record.kind != LEGAL_PERSON and gid not in with_decp:
                step.ended.append(Done(task.key, "sole trader"))
                continue
            events, result = graph.tell(record, gid, known, self.secret, task.result)
            step.events += _once(events, sent)
            outcome = "loaded" if result["edges"] or record.kind != LEGAL_PERSON else "no officers"
            step.ended.append(Done(task.key, outcome, result))
        return step

    def _known(self, batch: list[tuple[Task, Record]]) -> tuple[graph.Known, set[str]]:
        rows = self.reader.facts([t.data["gmr_id"] for t, _ in batch])
        officers = sorted({o.siren for _, r in batch for o in r.officers if o.siren})
        return graph.Known(
            facts={r["id"]: r["facts"] for r in rows},
            companies=self.reader.companies(officers) if officers else {},
            hidden=frozenset(f"{s:09d}" for s in self.stock.hidden(int(s) for s in officers)),
            owned={(owner, r["id"]) for r in rows for owner in r["owners"]},
        ), {r["id"] for r in rows if r["decp"]}


def _once(events: list[Event], sent: set[tuple[str, str, str]]) -> list[Event]:
    """Leave out what this step sends already: one person often runs several
    companies of a batch, and is announced with each."""
    out = []
    for event in events:
        key = (event[0], event[1], json.dumps(event[3], sort_keys=True))
        if key not in sent:
            sent.add(key)
            out.append(event)
    return out
