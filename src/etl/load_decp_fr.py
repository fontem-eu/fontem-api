"""DECP (France's essential public-procurement data) contracts -> events.

Every French public buyer publishes the essential data of its contracts
above 40,000 EUR (25,000 before 2020). Some 70 platforms collect them; a
community pipeline (decp-processing, on data.gouv.fr as "consolidées, format
tabulaire") merges them daily into one Parquet file, with INSEE's names,
activity and size of each company. It holds more sources than the finance
ministry's own file, and its merge is by id, so one contract still appears
under several.

This loader reads that file buyer by buyer (decp_fr_records), decides which
records are one contract (decp_fr_identity), assembles it and groups the
lots of a procedure (decp_fr_contracts), and emits:

- ``UpsertAuthority`` for a buyer the graph does not know. A buyer is looked
  up by SIRET, then SIREN, among existing authorities (TED stores either as
  ``national_id``), so a DECP and a TED contract of one buyer share its node.
- ``UpsertCompany`` for every holder: a SIREN names the company
  (``gmr_id.from_national_id('FRA', siren)``, ``registered_as`` the SIREN),
  which the register-number rule joins to the GLEIF, AMF and TED companies
  carrying it; a foreign VAT the company under that VAT. A holder whose id
  says nothing ("00001" outside the EU) is not a company.
- ``UpsertContract`` with ``source = 'decp-fr'`` and ``contract_key =
  'decp-fr:<uid>'``, one per contract, its ids in ``source_ids``.
- ``RetireRegisterContract`` when two contracts of an earlier run turn out to
  be one, or when the file no longer has one.
- ``AssertSameAs`` between a TED buyer without a SIREN (or with a wrong one)
  and the buyer its contracts show it to be (decp_fr_buyers).

**What the amounts are.** DECP states the awarded amount, or for a framework
its ceiling. ``decp_fr_contracts.value_marks`` withholds placeholders
(99,999,999,999) and what the source calls aberrant, and keeps out of totals
what it calls suspect, anything above a billion, and a framework's ceiling
already counted on another holder's contract.

**State**, beside the raw file: per shard of buyers, each contract's payload
digest and ids, so a contract keeps its key whatever feed is added later and
an unchanged one is not emitted again; the buyers' authorities; the companies'
digests. A file with a tenth fewer rows than the last one loaded is refused.

usage: python -m src.etl.load_decp_fr [--shards 0-99] [--dry-run] [--file F]
env: NEO4J_* (read: French authorities), the event log's (EventLog.from_env),
     DECP_RAW_* (fetch_base_pt.RawStore)
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import io
import json
import logging
import re
import sys
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

from fontem_event_schemas import builders

from src.etl import (decp_fr_buyers, decp_fr_contracts, decp_fr_identity, decp_fr_records,
                     fetch_decp_fr, gmr_id)
from src.etl import decp_fr_values as v
from src.etl.data_description import DataDescription
from src.etl.decp_fr_contracts import Contract, Holder
from src.services.location_service import LocationService

log = logging.getLogger(__name__)

DESCRIPTION = DataDescription(
    producer="load_decp_fr",
    label="DECP France contracts",
    theme="procurement",
    summary="Public contracts French buyers publish as essential procurement data, from 2018.",
    entities=("Contract", "Authority", "Company"),
    coverage=(
        "About 1.6 million contracts of 23,500 French public buyers, 2018 to today: those "
        "above 40,000 EUR (25,000 before 2020), procedures below the EU thresholds included. "
        "A contract several platforms publish is held once; one also published on TED is "
        "linked to the TED contract and counted once. A framework's amount is its ceiling, "
        "not what was bought. Amounts that are placeholders are withheld, implausible ones "
        "kept out of totals. Holders without a French or EU company number are not named."),
    upstream=("Données essentielles de la commande publique, consolidated by decp-processing "
              "(colibre.fr) on data.gouv.fr"),
    update_freq="weekly",
    answers=(
        "Which companies won a French town's contracts, and for how much",
        "What a French hospital, department or ministry bought, below the EU thresholds too",
        "Which French contracts carry social or environmental clauses",
        "How a French contract's price changed after it was signed",
    ),
    use=("Each contract with its buyer, holders, amount or ceiling, dates, procedure, place, "
         "clauses and modifications. Read weekly from the consolidated file on data.gouv.fr "
         "(cached), through the event log into the graph."),
    references=(
        {
            "name": ("Données essentielles de la commande publique consolidées "
                     "(format tabulaire)"),
            "publisher": "Colmo (decp-processing), from 70 publishers",
            "url": ("https://www.data.gouv.fr/datasets/donnees-essentielles-de-la-commande-"
                    "publique-consolidees-format-tabulaire"),
            "licence": "Licence Ouverte / Open Licence 2.0",
        },
    ),
)

IRI = "http://data.fontem.eu/id/"
SOURCE = "decp-fr"
PRODUCER = "load_decp_fr"
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_DAYS_PER_MONTH = 30.44
#: A file this much smaller than the last one loaded is a broken publication.
_SHRUNK = 0.9
#: More contracts than this share gone from a shard is the source's trouble,
#: not withdrawals.
_VANISHED = 0.05

Event = tuple[str, str, str, dict]


def source_id(chain_key: str) -> str:
    """A uid as a contract id a URL can carry: 1,400 hold spaces, accents,
    "*" or "#". What is replaced is told apart by a short hash."""
    safe = _UNSAFE.sub("-", chain_key.replace("@", "--")).strip("-")
    if safe == chain_key.replace("@", "--"):
        return safe
    return f"{safe}-{hashlib.sha1(chain_key.encode()).hexdigest()[:6]}"  # noqa: S324 -- a label


def company_id(holder: Holder) -> str:
    if holder.siren:
        return gmr_id.from_national_id("FRA", holder.siren)
    vat = holder.vat or ""
    return gmr_id.from_vat(_vat_country(vat) or vat[:2], vat)


def _vat_country(vat: str) -> str | None:
    return LocationService.to_alpha3("GR" if vat[:2] == "EL" else vat[:2])


def company_name(holder: Holder) -> str:
    """The name on the contract's party; the number where no feed names it."""
    name = re.sub(r"\s*\(.*$", "", holder.name or "").strip()
    return name or (f"SIREN {holder.siren}" if holder.siren else holder.vat or "-")


def french_company(supplier: decp_fr_records.Supplier) -> Event:
    """The company a SIREN names, as INSEE describes it."""
    gid = gmr_id.from_national_id("FRA", supplier.siren)
    payload = builders.upsert_company(
        gmr_id=gid, name=supplier.name or f"SIREN {supplier.siren}", country="FRA",
        identity={"registered_as": supplier.siren, "activity_code": supplier.activity,
                  "size_category": supplier.size, "city": supplier.city,
                  "nuts": v.DEPARTMENT_NUTS.get(supplier.department or "")})
    return "UpsertCompany", f"{IRI}Company/{gid}", "company", payload


def foreign_company(holder: Holder) -> Event:
    gid = company_id(holder)
    vat = holder.vat or ""
    payload = builders.upsert_company(gmr_id=gid, name=company_name(holder),
                                      country=_vat_country(vat), vat=vat)
    return "UpsertCompany", f"{IRI}Company/{gid}", "company", payload


@dataclass
class Buyers:
    """SIRET or SIREN -> authority_id: what the graph knows, what an earlier
    run settled (which wins, so a contract never changes buyer), and the ones
    this run announces."""
    known: dict[str, str]
    settled: dict[str, str] = field(default_factory=dict)
    announced: set[str] = field(default_factory=set)

    def authority(self, siret: str) -> tuple[str, bool]:
        """(authority_id, whether it is the loader's own)."""
        siren = siret[:9]
        own = str(uuid.uuid5(gmr_id.GMR_NAMESPACE, f"decp-fr-authority:{siren}"))
        found = self.settled.get(siret) or self.known.get(siret) or self.known.get(siren) or own
        self.settled[siret] = found
        return found, found == own


def authority_event(authority_id: str, row: dict[str, Any]) -> Event:
    payload = builders.upsert_authority(
        authority_id=authority_id, name=v.text(row.get("acheteur_nom")), country="FRA",
        national_id=str(row["acheteur_id"]), authority_type=v.text(row.get("acheteur_categorie")),
        city=v.text(row.get("acheteur_commune_nom")),
        nuts=v.DEPARTMENT_NUTS.get(str(row.get("acheteur_departement_code") or "")))
    return "UpsertAuthority", f"{IRI}Authority/{authority_id}", "authority", payload


def _contract_type(row: dict[str, Any]) -> str | None:
    """"Travaux", with the contract's nature when it is not a plain one."""
    kind, nature = v.text(row.get("type")), v.nature(row.get("nature"))
    if nature in (None, "Marché"):
        return kind
    return f"{kind} ({nature.lower()})" if kind else nature


def _modification_fields(contract: Contract) -> dict[str, Any]:
    mods = contract.modifications
    if not mods:
        return {}
    dated = all(m.date for m in mods)
    priced = all(m.amount is not None for m in mods)
    last_months = next((m.months for m in reversed(mods) if m.months), None)
    return {"modification_count": len(mods),
            "modification_dates": [m.date for m in mods] if dated else None,
            "modification_values": [m.amount for m in mods] if priced else None,
            "modified_execution_days": _days(last_months)}


def _days(months: int | None) -> int | None:
    return round(months * _DAYS_PER_MONTH) if months else None


def _framework_id(contract: Contract, siren: str) -> str | None:
    """The framework a call-off is placed under, by the buyer's number."""
    number = _UNSAFE.sub("", str(contract.row.get("idAccordCadre") or ""))
    return f"{SOURCE}:{siren}:{number}" if len(number) >= 4 else None


def contract_payload(contract: Contract, key: str, authority_id: str,
                     today: dt.date) -> dict[str, Any]:
    """The UpsertContract of one DECP contract."""
    row = contract.row
    siren = str(row["acheteur_id"])[:9]
    framework = _framework_id(contract, siren)
    notified = v.day(contract.notified, today)
    months = v.months(row.get("dureeMois"))
    parties = [builders.contract_party(
        company_gmr_id=company_id(h), name=company_name(h), role="winner",
        sme={"PME": True, "ETI": False, "GE": False}.get(h.size or ""))
        for h in contract.holders]
    return builders.upsert_contract(
        source=SOURCE, source_id=source_id(key), contract_key=f"{SOURCE}:{source_id(key)}",
        source_ids=contract.uids, source_feeds=contract.feeds,
        source_procedure_id=contract.procedure,
        title=contract.title, title_lang="fr" if contract.title else None,
        lot_title=contract.lot_title, authority_id=authority_id,
        company_gmr_id=parties[0]["company_gmr_id"] if parties else None,
        parties=parties or None, country="FRA",
        suppliers_withheld=[builders.withheld_supplier(name_raw=said, reason=why, role="winner")
                            for said, why in contract.unnamed] or None,
        publication_date=v.day(row.get("datePublicationDonnees"), today) or notified,
        signed_date=notified, cpv=str(row.get("codeCPV") or "")[:8] or None,
        nuts=v.place_nuts(row.get("lieuExecution_code"), row.get("lieuExecution_typeCode")),
        procedure_type=v.procedure_type(row.get("procedure")),
        procedure_type_raw=v.text(row.get("procedure")), contract_type=_contract_type(row),
        tenders_received=v.tenders(row.get("offresRecues"), contract.feeds),
        is_framework=contract.framework,
        framework_id=framework, framework_id_source=SOURCE if framework else None,
        framework_max_value_eur=_ceiling(contract),
        execution_days=_days(months), price_form=v.clause(row.get("formePrix")),
        price_types=v.clause(row.get("typesPrix")),
        purchasing_techniques=v.clause(row.get("techniques")),
        execution_terms=v.clause(row.get("modalitesExecution")),
        general_terms=v.clause(row.get("ccag")),
        social_considerations=v.clause(row.get("considerationsSociales")),
        environmental_considerations=v.clause(row.get("considerationsEnvironnementales")),
        is_green=v.has_clause(row.get("considerationsEnvironnementales")),
        is_innovative=row.get("marcheInnovant"), has_advance=row.get("attributionAvance"),
        advance_rate=v.share(row.get("tauxAvance")) or None,
        subcontracting_declared=row.get("sousTraitanceDeclaree"),
        group_type=v.clause(row.get("typeGroupementOperateurs")),
        eu_origin_share=v.share(row.get("origineUE")),
        national_origin_share=v.share(row.get("origineFrance")),
        **decp_fr_contracts.value_marks(contract), **_modification_fields(contract))


def _ceiling(contract: Contract) -> float | None:
    """A framework's amount is the most it may reach: stated as such too."""
    marks = decp_fr_contracts.value_marks(contract)
    return marks.get("value_eur") if contract.framework else None


def digest(payload: dict[str, Any]) -> str:
    """The SHA-1 of a payload: unchanged -> not emitted again."""
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(blob.encode()).hexdigest()  # noqa: S324 -- change detection


class State:
    """JSON documents beside the raw file: in MinIO, or in a directory when
    no store is configured."""

    def __init__(self, store, local_dir: Path) -> None:
        self._store, self._dir = store, local_dir

    def load(self, name: str) -> dict[str, Any]:
        path = self._dir / "state" / f"{name}.json.gz"
        if self._store is not None and self._store.sha1(f"state/{name}.json.gz"):
            path.parent.mkdir(parents=True, exist_ok=True)
            self._store.fetch_to(f"state/{name}.json.gz", path)
        if not path.exists():
            return {}
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return json.load(fh)

    def save(self, name: str, data: dict[str, Any]) -> None:
        path = self._dir / "state" / f"{name}.json.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
            gz.write(json.dumps(data, sort_keys=True).encode())
        path.write_bytes(buf.getvalue())
        if self._store is not None:
            sha1 = hashlib.sha1(buf.getvalue()).hexdigest()  # noqa: S324
            self._store.save(f"state/{name}.json.gz", path, sha1)


@dataclass
class Shard:
    """What one shard of buyers was last emitted as: contract id -> its
    payload's digest and its uids."""
    contracts: dict[str, dict[str, Any]]
    by_uid: dict[str, str] = field(init=False)
    seen: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.by_uid = {uid: key for key, held in self.contracts.items() for uid in held["uids"]}

    def key_for(self, contract: Contract) -> tuple[str, list[str]]:
        """(the uid the contract is keyed by, the other keys it was held
        under): the key most of its ids were emitted with, so a feed that
        joins later does not move it."""
        held = Counter(self.by_uid[u] for u in contract.uids if u in self.by_uid)
        free = [(-n, key) for key, n in held.items() if key not in self.seen]
        if not free:
            return contract.key, []
        keep = min(free)[1]
        return keep, sorted(key for _, key in free if key != keep)


def _contract_iri(key: str) -> str:
    return f"{IRI}Contract/{SOURCE}:{source_id(key)}"


def retirement(key: str, superseded_by: str | None = None) -> Event:
    payload = builders.retire_register_contract(
        contract_key=f"{SOURCE}:{source_id(key)}", source=SOURCE,
        superseded_by=f"{SOURCE}:{source_id(superseded_by)}" if superseded_by else None,
        reason="merged_copy" if superseded_by else "no_longer_published")
    return "RetireRegisterContract", _contract_iri(key), "contract", payload


def buyer_events(versions: list[decp_fr_records.Version], shard: Shard, buyers: Buyers,
                 today: dt.date) -> Iterator[tuple[str, list[Event]]]:
    """(what changed, its events) for each of one buyer's contracts."""
    groups = decp_fr_identity.merge(decp_fr_identity.chains(versions))
    contracts = [decp_fr_contracts.assemble(g) for g in groups]
    decp_fr_contracts.procedures(contracts)
    for contract in sorted(contracts, key=lambda c: c.key):
        key, merged = shard.key_for(contract)
        shard.seen.update((key, *merged))
        authority_id, own = buyers.authority(str(contract.row["acheteur_id"]))
        payload = contract_payload(contract, key, authority_id, today)
        sha = digest(payload)
        if shard.contracts.get(key, {}).get("sha") == sha and not merged:
            yield "unchanged", []
            continue
        events: list[Event] = []
        if own and authority_id not in buyers.announced:
            buyers.announced.add(authority_id)
            events.append(authority_event(authority_id, contract.row))
        events += [foreign_company(h) for h in contract.holders if not h.siren]
        events.append(("UpsertContract", _contract_iri(key), "contract", payload))
        events += [retirement(old, key) for old in merged]
        for old in merged:
            shard.contracts.pop(old, None)
        shard.contracts[key] = {"sha": sha, "uids": contract.uids}
        yield "emitted", events


def withdrawn(shard: Shard) -> list[Event]:
    """Contracts the file no longer has. Too many at once is a feed that
    failed, and they are kept."""
    gone = sorted(set(shard.contracts) - shard.seen)
    if not gone or len(gone) > max(20, _VANISHED * len(shard.contracts)):
        if gone:
            log.warning("%d of %d contracts are not in the file; kept", len(gone),
                        len(shard.contracts))
        return []
    for key in gone:
        del shard.contracts[key]
    return [retirement(key) for key in gone]


class Emitter:
    """Batches of events, each with the state that says they were sent."""

    def __init__(self, event_log, chunk: int = 2000) -> None:
        self._log, self._chunk, self._pending = event_log, chunk, []
        self.sent = 0

    def add(self, events: Iterable[Event]) -> None:
        self._pending.extend(events)
        if len(self._pending) >= self._chunk:
            self.flush()

    def flush(self) -> None:
        if not self._pending:
            return
        with self._log.batch(uuid.uuid4(), producer=PRODUCER) as emit:
            for event_type, iri, domain, payload in self._pending:
                emit.upsert(event_type, iri=iri, domain=domain, payload=payload)
        self.sent += len(self._pending)
        self._pending.clear()


def load_companies(path: Path, shards: range, state: State, emitter: Emitter) -> Counter:
    """Announce every French company of the file that is new or changed."""
    digests, counts = state.load("companies"), Counter()
    for supplier in decp_fr_records.suppliers(path, shards):
        if not v.siren_valid(supplier.siren):
            continue
        event = french_company(supplier)
        sha = digest(event[3])
        counts["companies"] += 1
        if digests.get(supplier.siren) != sha:
            digests[supplier.siren] = sha
            counts["companies emitted"] += 1
            emitter.add([event])
    # A contract may name a company by its VAT number or a mistyped SIRET
    # alone. Not announced, it would be a node without a name.
    for siren in sorted({s for raw in decp_fr_records.odd_ids(path, shards)
                         if (s := v.siren_of(raw))} - digests.keys()):
        event = french_company(decp_fr_records.Supplier(siren, None, None, None, None, None))
        digests[siren] = digest(event[3])
        counts["companies known by number"] += 1
        emitter.add([event])
    emitter.flush()
    state.save("companies", digests)
    return counts


def load_contracts(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    path: Path, shards: range, state: State, emitter: Emitter,
    known: dict[str, str], today: dt.date, scratch: Path | None = None,
) -> Counter:
    """Emit the shards' changed contracts; the state is saved shard by shard,
    after its events are sent."""
    buyers, counts = Buyers(known, state.load("buyers")), Counter()
    number, shard = -1, Shard({})

    def close() -> None:
        if number < 0:
            return
        gone = withdrawn(shard)
        counts["withdrawn"] += len(gone)
        emitter.add(gone)
        emitter.flush()
        state.save(f"contracts-{number:02d}", shard.contracts)
        state.save("buyers", buyers.settled)
        log.info("shard %02d: %s", number, dict(counts))

    for siren, versions in decp_fr_records.buyers(path, shards, scratch=scratch):
        if (found := decp_fr_records.shard_of(siren)) != number:
            close()
            number, shard = found, Shard(state.load(f"contracts-{found:02d}"))
        counts["buyers"] += 1
        for outcome, events in buyer_events(versions, shard, buyers, today):
            counts[outcome] += 1
            emitter.add(events)
    close()
    return counts


def load_known_authorities(driver) -> dict[str, str]:
    """SIRET, and SIREN, -> authority_id of the French authorities the graph
    holds; where several carry one number, the one with most contracts."""
    query = """
    MATCH (a:Authority) WHERE a.country = 'FRA' AND a.national_id IS NOT NULL
    RETURN a.national_id AS number, a.authority_id AS id,
           COUNT { (a)-[:AWARDED]->() } AS n
    ORDER BY n DESC, id
    """
    out: dict[str, str] = {}
    with driver.session(default_access_mode="READ") as session:
        for row in session.run(query):
            digits = re.sub(r"\D", "", str(row["number"] or ""))
            if siren := v.siren_of(row["number"]):
                out.setdefault(siren, row["id"])
                if len(digits) == 14:
                    out.setdefault(digits, row["id"])
    return out


_TED_TITLES = """
MATCH (a:Authority) WHERE a.authority_id STARTS WITH $page AND a.country = 'FRA'
MATCH (a)-[:AWARDED]->(k:Contract)
WHERE k.source IS NULL AND k.publication_date >= '2018-06' AND k.title IS NOT NULL
RETURN a.authority_id AS id, a.name AS name, a.national_id AS number,
       collect([k.title, k.publication_date]) AS bought
"""


def load_ted_buyers(driver) -> list[decp_fr_buyers.TedBuyer]:
    """The French authorities of the graph's TED contracts since DECP began,
    a few hundred at a time (a transaction has 90 s)."""
    out = []
    with driver.session(default_access_mode="READ") as session:
        for page in range(256):
            for row in session.run(_TED_TITLES, page=f"{page:02x}"):
                titles = [(v.fold(title), dt.date.fromisoformat(day[:10]))
                          for title, day in row["bought"]]
                out.append(decp_fr_buyers.TedBuyer(row["id"], row["name"] or "",
                                                   v.siren_of(row["number"]), titles))
    return out


def link_buyers(path: Path, ted_buyers: list[decp_fr_buyers.TedBuyer], state: State,
                emitter: Emitter) -> Counter:
    """Join each TED buyer its contracts identify to the authority that
    buyer's DECP contracts hang off. A pair is asserted once."""
    by_siren = {siret[:9]: authority for siret, authority in sorted(state.load("buyers").items())}
    known, counts = state.load("links"), Counter()
    for link in decp_fr_buyers.links(ted_buyers, path):
        ours = by_siren.get(link.siren)
        if ours is None or ours == link.authority_id:
            continue
        counts["buyers identified"] += 1
        if known.get(link.authority_id) == ours:
            continue
        known[link.authority_id] = ours
        counts["buyers linked"] += 1
        iri = f"{IRI}Authority/{link.authority_id}"
        emitter.add([("AssertSameAs", iri, "authority", builders.assert_same_as(
            a_iri=iri, b_iri=f"{IRI}Authority/{ours}", confidence=decp_fr_buyers.CONFIDENCE,
            method=decp_fr_buyers.METHOD))])
    emitter.flush()
    state.save("links", known)
    return counts


def check_size(rows: int, last: int | None) -> None:
    """Refuse a file that lost a tenth of its rows since the last load."""
    if last and rows < _SHRUNK * last:
        raise SystemExit(f"DECP file has {rows} rows, the last one loaded {last}: refused "
                         "(--force loads it all the same)")


def _from_graph(read):  # pragma: no cover - wiring
    """What ``read`` returns from the graph NEO4J_* names."""
    import os  # pylint: disable=import-outside-toplevel
    from neo4j import GraphDatabase  # pylint: disable=import-outside-toplevel
    driver = GraphDatabase.driver(os.environ["NEO4J_URI"],
                                  auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]))
    try:
        return read(driver)
    finally:
        driver.close()


def _output(dry_run: bool, store, cache: Path):  # pragma: no cover - wiring
    """(event log, state): a dry run writes nowhere."""
    if dry_run:
        from src.etl.dry_run_log import DryRunEventLog  # pylint: disable=import-outside-toplevel
        return DryRunEventLog(), State(None, cache / "dry-run")
    from fontem_events import EventLog  # pylint: disable=import-outside-toplevel
    return EventLog.from_env(), State(store, cache)


def parse_shards(raw: str) -> range:
    """"0-99", or "7" for one shard."""
    first, _, last = raw.partition("-")
    shards = range(int(first), int(last or first) + 1)
    if not shards or shards.start < 0 or shards.stop > 100:
        raise argparse.ArgumentTypeError(f"shards are 0-99, not {raw!r}")
    return shards


def main(argv: list[str] | None = None) -> None:  # pragma: no cover - wiring
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--shards", type=parse_shards, default=range(100),
                        help="buyers by the last two digits of their SIREN (a slice: 0-1)")
    parser.add_argument("--cache", type=Path, default=Path("/tmp/decp-fr"))
    parser.add_argument("--file", type=Path, help="a file already here (nothing is fetched)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true", help="load a file that shrank")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    store = fetch_decp_fr.store_from_env()
    path = args.file or fetch_decp_fr.latest(args.cache, store)
    event_log, state = _output(args.dry_run, store, args.cache)
    meta, rows = state.load("meta"), decp_fr_records.rows_in(path)
    if not args.force:
        check_size(rows, meta.get("rows"))
    known = _from_graph(load_known_authorities)
    log.info("%d rows; %d French authority numbers known", rows, len(known))
    emitter, today = Emitter(event_log), dt.datetime.now(dt.timezone.utc).date()
    counts = load_companies(path, args.shards, state, emitter)
    log.info("%s", dict(counts))
    args.cache.mkdir(parents=True, exist_ok=True)
    counts += load_contracts(path, args.shards, state, emitter, known, today, args.cache)
    counts += link_buyers(path, _from_graph(load_ted_buyers), state, emitter)
    state.save("meta", {"rows": rows, "loaded": today.isoformat()})
    log.info("done: %s, %d events", dict(counts), emitter.sent)
    print(getattr(event_log, "counts", ""), file=sys.stderr)


if __name__ == "__main__":  # pragma: no cover
    main()
