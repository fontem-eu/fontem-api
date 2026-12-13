"""A company's record -> events, against what the last run said.

What is said of a company, in the vocabulary of docs/ownership-model.md,
``source_dataset`` "inpi-rne":

    a person who runs it             (:Person)-[:DIRECTS {role, current}]->
    a company that runs it           (:Company)-[:DIRECTOR_OF {role, current}]->
    a partner                        ()-[:OWNS {role, current}]->

Someone with several roles has one edge, with the roles in one line. A
partner's share is not in the register, so none is given. The company's own
facts go only where the graph has none, or has what we said before: GLEIF's
and INSEE's stand.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator

from fontem_event_schemas import builders

from src.etl import gmr_id
from src.etl.company_dates import FILLER_DAYS
from src.etl.load_ftm import edge_iri
from src.inpi_rne.record import (
    PARTNERS, RUNS, UNSPECIFIED, Officer, Person, Record,
)
from src.triggers.model import Event

DATASET = "inpi-rne"
IRI = "http://data.fontem.eu/id/"
#: Raised when the same record would be told differently: everything is then
#: sent again.
MAPPING = 2


def person_id(person: Person, secret: str) -> str:
    """The person's id in the graph: the same at every company. It is made
    with a secret, since a name and 1,200 possible months could otherwise be
    tried until the id, and so the month of birth, came out."""
    return str(uuid.uuid5(gmr_id.GMR_NAMESPACE, f"{DATASET}:{secret}:{person.key}"))


@dataclass
class Known:
    """What the graph holds that matters to a batch of records."""

    #: gmr_id -> the facts the company has already.
    facts: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: SIREN -> gmr_id of companies named as officers.
    companies: dict[str, str] = field(default_factory=dict)
    #: SIRENs that may not be named.
    hidden: frozenset[str] = frozenset()
    #: (owner, company) pairs whose stake another source states.
    owned: set[tuple[str, str]] = field(default_factory=set)


@dataclass
class _Tie:
    """What one holder is to the company, over all its entries."""

    node: str
    label: str
    runs: list[str] = field(default_factory=list)
    shares: list[str] = field(default_factory=list)
    current: bool = False
    #: Runs it in a role the register files as "other".
    unspecified: bool = False


def _company_id(siren: str, known: Known) -> str:
    return known.companies.get(siren) or gmr_id.from_national_id("FRA", siren)


def _ties(officers: Iterable[Officer], known: Known, secret: str) -> list[_Tie]:
    """One tie per holder. An entry no longer current adds its role only
    where the holder has no current one."""
    ties: dict[str, _Tie] = {}
    for officer in sorted(officers, key=lambda o: not o.current):
        if officer.siren in known.hidden:
            continue
        if officer.person:
            node, label = person_id(officer.person, secret), "Person"
        else:
            node, label = _company_id(officer.siren, known), "Company"
        tie = ties.setdefault(node, _Tie(node, label, current=officer.current))
        if officer.current != tie.current:
            continue
        tie.runs += [RUNS[r] for r in officer.roles if r in RUNS and RUNS[r] not in tie.runs]
        tie.unspecified |= "99" in officer.roles
        tie.shares += [PARTNERS[r] for r in officer.roles
                       if r in PARTNERS and PARTNERS[r] not in tie.shares]
    return list(ties.values())


def _stated(tie: _Tie, owned_elsewhere: bool) -> Iterator[tuple[str, dict[str, Any]]]:
    """(predicate, its properties) for each edge one tie makes."""
    if tie.runs or tie.unspecified:
        yield ("directs" if tie.label == "Person" else "directorOf",
               {"role": "; ".join(tie.runs) or UNSPECIFIED})
    if tie.shares and not owned_elsewhere:
        yield "owns", {"role": "; ".join(tie.shares)}


def _edges(company: str, ties: Iterable[_Tie], known: Known) -> dict[str, dict[str, Any]]:
    """Every edge the record states: iri -> its UpsertRelationship payload."""
    return {
        edge_iri(tie.node, predicate, company): builders.upsert_relationship(
            src_iri=f"{IRI}{tie.label}/{tie.node}", dst_iri=f"{IRI}Company/{company}",
            predicate=predicate,
            properties={"source_dataset": DATASET, "current": tie.current, **properties})
        for tie in ties if tie.node != company
        for predicate, properties in _stated(tie, (tie.node, company) in known.owned)}


def _company(gid: str, **fields: Any) -> Event:
    payload = builders.upsert_company(gmr_id=gid, country="FRA", **fields)
    return "UpsertCompany", f"{IRI}Company/{gid}", "company", payload


def _people(record: Record, secret: str) -> list[Event]:
    people = {person_id(o.person, secret): o.person for o in record.officers if o.person}
    return [("UpsertPerson", f"{IRI}Person/{gid}", "person", builders.upsert_person(
        gmr_id=gid, name=p.name, first_name=p.first_name, last_name=p.last_name,
        aliases=[p.birth_name] if p.birth_name else None, source_dataset=DATASET))
        for gid, p in people.items()]


def _new_companies(record: Record, known: Known) -> list[Event]:
    """Officers' companies the graph does not hold: one step out."""
    new = {o.siren: o.company_name for o in record.officers
           if o.siren and o.siren not in known.companies and o.siren not in known.hidden}
    return [_company(_company_id(siren, known), name=name or f"SIREN {siren}",
                     identity={"registered_as": siren}) for siren, name in new.items()]


#: Facts the sink can also take away again (an explicit null).
_WITHDRAWABLE = ("share_capital", "share_capital_currency", "struck_off_date")


def _mine(record: Record, have: dict[str, Any], before: dict[str, Any] | None) -> dict[str, Any]:
    """What the graph holds of the company because we said it, as it was
    said. The first load kept no note of that. For it: nobody else states a
    capital or a strike-off date, and a creation date that reads as that load
    gave it is ours (GLEIF's carry a time of day)."""
    if before and "facts" in before:
        said = before["facts"]
    else:
        said = {k: have.get(k) for k in _WITHDRAWABLE}
        said["entity_creation_date"] = record.first_created
    return {k: v for k, v in said.items() if v is not None and have.get(k) == v}


def _facts_to_tell(record: Record, have: dict[str, Any],
                   mine: dict[str, Any]) -> dict[str, Any]:
    """The facts to send: what the graph lacks or holds a filler for, what
    we said and the register now says otherwise, and a null for what we said
    and it no longer says. A capital goes with its currency. A name goes
    only to a company known by its number (DECP has contracts like that)."""
    out = {}
    if record.name and (have.get("name") or "SIREN ").startswith("SIREN "):
        out["name"] = record.name
    for key, value in record.facts.items():
        held = have.get(key)
        blank = held in (None, "") or str(held)[:10] in FILLER_DAYS
        if blank or (key in mine and held != value):
            out[key] = value
    if "share_capital" in out:
        out["share_capital_currency"] = record.facts["share_capital_currency"]
    else:
        out.pop("share_capital_currency", None)
    out.update({k: None for k in _WITHDRAWABLE if k in mine and k not in record.facts})
    return out


def _digest(payload: dict[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.blake2b(blob.encode(), digest_size=12).hexdigest()


def tell(record: Record, gid: str, known: Known, secret: str,
         before: dict[str, Any] | None) -> tuple[list[Event], dict[str, Any]]:
    """The events that bring the graph up to date with one company's record,
    and what the next run needs to do the same: the facts that are ours, and
    of each edge what kind of node it comes from and a digest.

    An edge is sent when it is new or changed. One the register no longer
    states at all is taken back, if this dataset made it."""
    said = (before or {}).get("edges") or {}
    edges = _edges(gid, _ties(record.officers, known, secret), known)
    told = {iri: [payload["src_iri"].split("/")[-2], _digest(payload)]
            for iri, payload in edges.items()}
    changed = [iri for iri in edges if said.get(iri) != told[iri]]
    have = known.facts.get(gid) or {}
    mine = _mine(record, have, before)
    facts = _facts_to_tell(record, have, mine)
    events: list[Event] = []
    if facts:
        events.append(_fact_event(gid, facts))
    if changed:
        events += _new_companies(record, known) + _people(record, secret)
        events += [("UpsertRelationship", iri, "company", edges[iri]) for iri in changed]
    named = {payload["src_iri"] for payload in edges.values()}
    events += [event for event in take_back({iri: said[iri] for iri in said if iri not in edges})
               if event[1] not in named]
    ours = {k: v for k, v in {**mine, **facts}.items() if v is not None}
    return events, {"edges": told, "facts": ours}


def _fact_event(gid: str, facts: dict[str, Any]) -> Event:
    """UpsertCompany with the facts, nulls included (builders drop them)."""
    stated = {k: v for k, v in facts.items() if v is not None}
    kind, iri, domain, payload = _company(gid, name=stated.pop("name", None),
                                          postal_code=stated.pop("postal_code", None),
                                          identity=stated)
    return kind, iri, domain, {**payload, **{k: None for k, v in facts.items() if v is None}}


def take_back(said: dict[str, list[str]]) -> list[Event]:
    """Retract edges sent before, and the people they came from: the sink
    keeps a person anything else still links to. The iri holds the two ids
    and the predicate between them."""
    out, people = [], set()
    for iri in sorted(said):
        label, ends = said[iri][0], iri.rsplit("/", 1)[1]
        out.append(("RetractRelationship", iri, "company", builders.retract_relationship(
            src_iri=f"{IRI}{label}/{ends[:36]}", dst_iri=f"{IRI}Company/{ends[-36:]}",
            predicate=ends[37:-37], source_dataset=DATASET)))
        if label == "Person":
            people.add(f"{IRI}Person/{ends[:36]}")
    return out + [("RetractMintedEntity", iri, "person", builders.retract_minted_entity(
        entity_iri=iri, source_dataset=DATASET)) for iri in sorted(people)]
