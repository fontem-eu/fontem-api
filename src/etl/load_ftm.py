"""
FollowTheMoney (FtM) files → event log, company-only
=====================================================
FtM is the entity format of the investigative-data field: OpenSanctions
publishes national company registers, sanctions lists and its ICIJ
Offshore Leaks conversion in it, and DARC publishes its EU mappings in
it. One loader for the format replaces a parser per register.

Only legal entities are loaded. ``Person`` entities are dropped, and so
is every relationship that touches one; a register entry whose legal
form is a natural person's trade (a sole trader, a family farm) is
dropped like a person; and in datasets whose ``LegalEntity`` records mix
people with companies (ICIJ's officers) only names carrying a legal-form
word are kept. Every drop is counted in the run log.

Mapping
-------
- ``Company``, ``Organization``, ``LegalEntity``, ``PublicBody`` →
  ``:Company``. Identity goes through the consolidator's /resolve (LEI,
  VAT, national register number with its country, then exact name and
  country; fuzzy candidates are never taken, and exact twins resolve to
  the LEI-bearing node). Otherwise a deterministic id is minted from the
  LEI, else the VAT, else the register number, else the name; an entity
  with neither a country nor a hard id is keyed by its FtM id so two
  same-named bodies in unknown countries never merge. Only newly minted
  companies get an UpsertCompany, so an existing node's name is never
  overwritten by a register's spelling.
- ``Ownership`` (owner → asset) → ``OWNS``; ``Control`` → ``CONTROLS``;
  ``Directorship`` (director → organisation) → ``DIRECTOR_OF``;
  ``Representation`` (agent → client) → ``REPRESENTATIVE_OF`` — each
  only between two kept legal entities, carrying role, percentage,
  shares, dates and the dataset as provenance. ``DIRECTS`` and
  ``REPRESENTS`` are not reused: they mean a person's directorship and a
  lobbyist's client elsewhere in the graph.
- Everything else (``Sanction``, ``Payment``, ``UnknownLink``, …) is
  counted and skipped for now.

The file is read three times (classify every id; keep the relationships
between legal entities; resolve and emit the companies), so memory grows
with the number of ids, not with the file.

Usage:
    python -m src.etl.load_ftm --dataset lv_business_register --only-linked
    python -m src.etl.load_ftm --dataset sk_rpvs --dry-run
    python -m src.etl.load_ftm --file /tmp/entities.ftm.json --dataset-name icij_offshoreleaks
"""

from __future__ import annotations

import argparse
import json
import logging
import pathlib
import re
import sys
import tempfile
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterator

import httpx

from src.etl import gmr_id
from src.etl._hooks import resolve_entity
from src.etl._http import HTTP_HEADERS
from src.etl.data_description import DataDescription
from src.etl.identifiers import canon_lei, canon_vat
from src.services.location_service import LocationService

DESCRIPTION = DataDescription(
    producer="load_ftm",
    label="Company ownership from national registers (FollowTheMoney)",
    theme="corporate",
    summary=("Which companies own, control or sit on the board of other companies, from "
             "national company registers republished by OpenSanctions."),
    entities=("Company",),
    coverage=(
        "Company-to-company links only. People who own or direct a company are never "
        "loaded, and neither are sole traders or family farms, so a company owned by a "
        "person shows no owner here and a missing owner does not mean the company has "
        "none. Loaded so far: the Latvian Register of Enterprises (shareholders that are "
        "companies, and companies on another company's board; about 17,000 links between "
        "22,500 companies, including foreign parent companies named only by name). "
        "Ownership carries the share count and value as registered, not a percentage. "
        "Links are as of the register's last OpenSanctions export, refreshed monthly; "
        "ended stakes may still show until the register drops them."
    ),
    upstream="OpenSanctions, republishing national company registers",
    update_freq="monthly",
    answers=(
        "Which companies own shares in a Latvian company, and how many shares",
        "Which Latvian companies a company owns, including foreign parents",
        "Which companies sit on the board of a Latvian company",
        "Since when a company has held its stake",
        "The register number of a Latvian company",
    ),
    use=("Company-to-company ownership and board links: each register's FollowTheMoney "
         "export from OpenSanctions is read monthly, every person and sole trader is "
         "removed, and the companies are matched to the ones already in the graph by "
         "register number, VAT, LEI or exact name."),
    references=(
        {
            "name": "Latvian Register of Enterprises, via OpenSanctions (lv_business_register)",
            "publisher": "Register of Enterprises of the Republic of Latvia",
            "maintainer": "OpenSanctions",
            "url": "https://www.opensanctions.org/datasets/lv_business_register/",
            "licence": "CC BY-NC 4.0 (OpenSanctions)",
            "licence_url": "https://www.opensanctions.org/licensing/",
        },
        {
            "name": "FollowTheMoney data model",
            "publisher": "OpenSanctions",
            "url": "https://followthemoney.tech/",
            "licence": "MIT",
        },
    ),
)


logger = logging.getLogger(__name__)

PRODUCER = "load_ftm"
_IRI = "http://data.fontem.eu/id/"
OPENSANCTIONS_INDEX = "https://data.opensanctions.org/datasets/latest/{name}/index.json"

ORG_SCHEMATA = frozenset({"Company", "Organization", "LegalEntity", "PublicBody"})

#: FtM interval schema → (source property, target property, predicate).
EDGES = {
    "Ownership": ("owner", "asset", "owns"),
    "Control": ("controller", "controlled", "controls"),
    "Directorship": ("director", "organization", "directorOf"),
    "Representation": ("agent", "client", "representativeOf"),
}

#: Words that mark a name as a legal entity's, across the registers and
#: offshore jurisdictions FtM datasets cover. Used only where a dataset's
#: LegalEntity records also hold people (ICIJ officers).
_LEGAL_FORM_TOKENS = re.compile(
    r"(?i)(?<![\w])("
    r"ltd|limited|llc|l\.l\.c|llp|l\.p|lp|plc|inc|incorporated|corp|corporation|co|company|"
    r"s\.?a|s\.?a\.?s|s\.?a\.?r\.?l|s\.?à\.? ?r\.?l|s\.?r\.?l|s\.?p\.?a|s\.?l|s\.?c\.?a|"
    r"gmbh|ag|kg|kgaa|se|b\.?v|n\.?v|oy|oyj|ab|as|a/s|aps|asa|oü|ou|uab|sia|kft|zrt|nyrt|"
    r"sp\. ?z ?o\.? ?o|s\.?r\.?o|a\.?s|d\.?o\.?o|d\.?d|ood|ead|eood|ltda|pte|pty|bhd|sdn|"
    r"k\.?k|sicav|sicaf|spf|soparfi|"
    r"foundation|stiftung|fondation|fundación|fondazione|anstalt|establishment|trust|"
    r"trustees?|nominees?|holdings?|group|partners|partnership|bank|fund|capital|"
    r"ventures|investments?|enterprises?|international|management|services|"
    r"consultants?|associates|properties|trading|industries"
    r")(?![\w])"
)


@dataclass(frozen=True)
class Profile:
    """What the loader must know about one dataset that the FtM records
    themselves don't say."""

    #: Alpha-3 for register entries that carry a number but no country.
    country: str | None = None
    #: Legal forms that are a natural person's trade: dropped like a person.
    person_forms: frozenset[str] = frozenset()
    #: Legal forms that mean "registered abroad": no default country.
    foreign_forms: frozenset[str] = frozenset()
    #: LegalEntity records mix people with companies (ICIJ officers).
    untyped_legal_entities: bool = False
    #: Load only the legal entities that own, control or direct another:
    #: a register's other companies add nodes and no relationship.
    only_linked: bool = False
    #: Where a legal entity's VAT number is this prefix + its register
    #: number (Latvia: LV + the 11-digit code), the derived VAT finds a
    #: company another source holds only by VAT. Lookup only: never stored.
    vat_prefix: str | None = None


PROFILES: dict[str, Profile] = {
    # 1.54M entities; 16,874 relationships between legal entities touching
    # 22,558 of its 403,808 companies (measured 2026-11-22).
    "lv_business_register": Profile(
        country="LVA",
        only_linked=True,
        # 53 of the 16,430 companies the first shared run minted had a VAT
        # twin (LV + register number), 34 of them later fuzzy-linked.
        vat_prefix="LV",
        person_forms=frozenset({
            "Individuālais komersants", "Individuālais uzņēmums", "Zemnieku saimniecība",
            "Zvejnieku saimniecība", "Ģimenes uzņēmums",
        }),
    ),
    # The public-sector partners register names beneficial owners, who are
    # people: 0 relationships survive company-only (measured 2026-11-22).
    # Kept for its legal-form lists; not worth scheduling.
    "sk_rpvs": Profile(
        country="SVK",
        person_forms=frozenset({
            "FyzickaOsobaPodnikatel",
            "Podnikateľ-fyzická osoba-nezapísaný v obchodnom registri",
            "Podnikateľ-fyzická osoba-zapísaný v obchodnom registri",
            "Fyzická osoba-príležitostne činná-zapísaná v registri daňového informačného systému",
            "Samostatne hospodáriaci roľník nezapísaný v obchodnom registri",
            "Samostatne hospodáriaci roľník zapísaný v obchodnom registri",
        }),
        foreign_forms=frozenset({
            "Zahraničná osoba, právnická osoba so sídlom mimo územia SR",
        }),
    ),
    "icij_offshoreleaks": Profile(untyped_legal_entities=True),
}


# ── reading ──────────────────────────────────────────────────


def read_entities(path: pathlib.Path) -> Iterator[dict]:
    """Every entity in an FtM JSON-lines file."""
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                yield json.loads(line)


def _first(props: dict, *keys: str) -> str | None:
    for key in keys:
        for value in props.get(key) or ():
            value = str(value).strip()
            if value:
                return value
    return None


def _country(props: dict) -> str | None:
    raw = _first(props, "jurisdiction", "country", "mainCountry")
    return LocationService.to_alpha3(raw) if raw else None


@dataclass(frozen=True)
class Org:  # pylint: disable=too-many-instance-attributes
    """A legal entity, as much of it as the graph takes."""

    ftm_id: str
    schema: str
    name: str | None
    country: str | None
    lei: str | None = None
    vat: str | None = None
    registered_as: str | None = None
    legal_form: str | None = None
    active: bool | None = None
    created: str | None = None
    aliases: tuple[str, ...] = ()


def org_from_entity(entity: dict, profile: Profile) -> Org:
    """The Org an FtM legal-entity record describes."""
    props = entity.get("properties") or {}
    forms = props.get("legalForm") or []
    registered_as = _first(props, "registrationNumber")
    country = _country(props)
    if (country is None and registered_as and profile.country
            and not any(f in profile.foreign_forms for f in forms)):
        country = profile.country
    names = [n.strip() for n in props.get("name") or [] if str(n).strip()]
    aliases = [a for a in (props.get("alias") or []) + (props.get("previousName") or [])
               if a and a not in names[:1]]
    dissolved = bool(props.get("dissolutionDate")) or any(
        str(s).strip().lower() in {"l", "dissolved", "liquidated", "inactive", "struck off"}
        for s in props.get("status") or ())
    return Org(
        ftm_id=entity["id"],
        schema=entity["schema"],
        name=names[0] if names else None,
        country=country,
        lei=canon_lei(_first(props, "leiCode")),
        vat=canon_vat(_first(props, "vatCode")),
        registered_as=re.sub(r"\s+", "", registered_as) if registered_as else None,
        # A register may give a code and a label ("PravnickaOsoba",
        # "Spoločnosť s ručením obmedzeným"): prefer the label.
        legal_form=next((f for f in forms if " " in f), forms[0] if forms else None),
        active=False if dissolved else None,
        created=_first(props, "incorporationDate"),
        aliases=tuple(dict.fromkeys(aliases))[:20],
    )


def person_like(entity: dict, profile: Profile) -> bool:
    """A legal-entity record that is really a natural person: a sole
    trader's register entry, or (in mixed datasets) a LegalEntity whose
    name carries no legal-form word."""
    props = entity.get("properties") or {}
    if any(f in profile.person_forms for f in props.get("legalForm") or ()):
        return True
    if profile.untyped_legal_entities and entity["schema"] == "LegalEntity":
        name = _first(props, "name") or ""
        return not _LEGAL_FORM_TOKENS.search(name)
    return False


# ── pass 1 + 2: classify ids, keep relationships between legal entities ──


@dataclass
class Stats:  # pylint: disable=too-many-instance-attributes
    """What the run read, kept and dropped."""

    entities: int = 0
    persons: int = 0
    person_like: int = 0
    orgs: int = 0
    edges_kept: int = 0
    edges_person: int = 0
    edges_unknown_endpoint: int = 0
    skipped_schemata: Counter = field(default_factory=Counter)
    kept_by_schema: Counter = field(default_factory=Counter)


PERSON, ORG = 0, 1


def classify(entities, profile: Profile, stats: Stats) -> dict[str, int]:
    """Pass 1: every person and legal-entity id, by kind."""
    kinds: dict[str, int] = {}
    for entity in entities:
        stats.entities += 1
        schema = entity.get("schema")
        if schema == "Person":
            stats.persons += 1
            kinds[entity["id"]] = PERSON
        elif schema in ORG_SCHEMATA:
            if person_like(entity, profile):
                stats.person_like += 1
                kinds[entity["id"]] = PERSON
            else:
                stats.orgs += 1
                kinds[entity["id"]] = ORG
        elif schema not in EDGES:
            stats.skipped_schemata[schema] += 1
    return kinds


@dataclass(frozen=True)
class Edge:  # pylint: disable=too-many-instance-attributes
    """One relationship between two kept legal entities."""

    ftm_id: str
    schema: str
    src: str
    dst: str
    props: tuple[tuple[str, object], ...]
    valid_from: str | None = None
    valid_to: str | None = None


def _number(value: str | None) -> float | None:
    try:
        return float(str(value).replace(",", ".").rstrip("%")) if value else None
    except ValueError:
        return None


def edge_properties(props: dict, schema: str, n_owners: int) -> dict[str, object]:
    """The relationship's own facts, Neo4j-storable."""
    roles = [str(r).strip() for r in props.get("role") or () if str(r).strip()]
    out: dict[str, object] = {
        "role": "; ".join(dict.fromkeys(roles)) or None,
        "percentage": _number(_first(props, "percentage")),
        "shares_count": _number(_first(props, "sharesCount")),
        "shares_value": _first(props, "sharesValue"),
        "shares_currency": _first(props, "sharesCurrency"),
        "shares_type": _first(props, "sharesType"),
        "ownership_type": _first(props, "ownershipType"),
        "control_type": _first(props, "controlType"),
        "status": _first(props, "status"),
        "ftm_schema": schema,
        "statement_parties": n_owners if n_owners > 1 else None,
    }
    return {k: v for k, v in out.items() if v is not None}


def collect_edges(entities, kinds: dict[str, int], stats: Stats) -> list[Edge]:
    """Pass 2: the relationships whose both ends are kept legal entities.
    A statement naming several owners (or assets) becomes one edge per
    pair, flagged with how many parties shared the statement."""
    edges: list[Edge] = []
    for entity in entities:
        schema = entity.get("schema")
        if schema not in EDGES:
            continue
        src_key, dst_key, _ = EDGES[schema]
        props = entity.get("properties") or {}
        srcs, dsts = props.get(src_key) or [], props.get(dst_key) or []
        shared = edge_properties(props, schema, max(len(srcs), len(dsts)))
        for src in srcs:
            for dst in dsts:
                kinds_pair = (kinds.get(src), kinds.get(dst))
                if PERSON in kinds_pair:
                    stats.edges_person += 1
                elif kinds_pair != (ORG, ORG):
                    stats.edges_unknown_endpoint += 1
                elif src != dst:
                    stats.edges_kept += 1
                    stats.kept_by_schema[schema] += 1
                    edges.append(Edge(
                        ftm_id=entity["id"], schema=schema, src=src, dst=dst,
                        props=tuple(shared.items()),
                        valid_from=_first(props, "startDate", "date"),
                        valid_to=_first(props, "endDate")))
    return edges


# ── identity ─────────────────────────────────────────────────


_EXACT_TIERS = frozenset({"lei", "vat", "cik", "registered_as", "name_country"})


@dataclass(frozen=True)
class Resolved:
    """An org's company id and how it was found."""

    gmr_id: str
    tier: str
    created: bool


def mint(org: Org) -> tuple[str, str]:
    """A deterministic id for an org the graph doesn't hold yet."""
    if org.lei:
        return gmr_id.from_lei(org.lei), "new_lei"
    if org.vat:
        country = org.country or LocationService.to_alpha3(org.vat[:2]) or org.vat[:2]
        return gmr_id.from_vat(country, org.vat), "new_vat"
    if org.registered_as and org.country:
        return gmr_id.from_national_id(org.country, org.registered_as), "new_national_id"
    if org.name and org.country:
        return gmr_id.from_name(org.country, org.name), "new_name"
    # No country and no hard id: keyed by the record, so same-named bodies
    # in unknown countries never merge (cf. Kohesio's beneficiary keys).
    return gmr_id.from_name("XX", f"ftm:{org.ftm_id}"), "new_ftm_id"


def vat_hint(org: Org, profile: Profile) -> str | None:
    """The VAT number a register entry implies, where the profile says the
    country derives it from the register number; None otherwise."""
    if (profile.vat_prefix and not org.vat and org.registered_as
            and org.country == profile.country):
        return canon_vat(profile.vat_prefix + org.registered_as)
    return None


def resolve_org(org: Org, *, resolver=None, client: httpx.Client | None = None,
                derived_vat: str | None = None) -> Resolved:
    """An existing company via /resolve, else a minted id. Fuzzy
    candidates are never taken; exact twins go to the LEI-bearing node.

    ``derived_vat`` is asked only when the plain lookup would mint, and only
    a VAT match is taken from it. Asked first, it would outrank the register
    number and move a company this loader minted on an earlier run (found by
    its register number) to the VAT node, stranding the earlier edges."""
    resolver = resolver or resolve_entity
    result = resolver(entity_type="Company", name=org.name, country=org.country,
                      lei=org.lei, vat=org.vat, registered_as=org.registered_as,
                      client=client)
    if result is not None and result.hint == "matched" and result.match is not None:
        return Resolved(result.match.gmr_id, result.match.tier, False)
    exact = [c for c in (result.candidates if result is not None else ())
             if c.tier in _EXACT_TIERS]
    if exact:
        pick = next((c for c in exact if c.lei), exact[0])
        return Resolved(pick.gmr_id, f"{pick.tier}_twins", False)
    if derived_vat and result is not None:
        hinted = resolver(entity_type="Company", name=org.name, country=org.country,
                          vat=derived_vat, client=client)
        if (hinted is not None and hinted.hint == "matched" and hinted.match is not None
                and hinted.match.tier == "vat"):
            return Resolved(hinted.match.gmr_id, "vat_from_register", False)
    gid, tier = mint(org)
    return Resolved(gid, tier + ("_unresolved" if result is None else ""), True)


def company_payload(org: Org, gid: str) -> dict:
    """UpsertCompany for a newly minted company."""
    from fontem_event_schemas import builders  # pylint: disable=import-outside-toplevel
    # No address: a small company's registered office is often its owner's
    # flat, and the graph keeps no data about people.
    identity = {
        "registered_as": org.registered_as,
        "entity_creation_date": org.created,
        "aliases": list(org.aliases),
    }
    # No legal_form either: the graph holds GLEIF's ELF codes there
    # ("8888", "2HBR"), and a register's own label would mix conventions.
    return builders.upsert_company(
        gmr_id=gid, name=org.name, country=org.country, lei=org.lei, vat=org.vat,
        active=org.active, identity=identity)


def edge_payload(edge: Edge, src: str, dst: str, dataset: str) -> dict:
    """UpsertRelationship for one kept relationship."""
    from fontem_event_schemas import builders  # pylint: disable=import-outside-toplevel
    props = dict(edge.props)
    props.update({"source_dataset": dataset, "ftm_id": edge.ftm_id})
    return builders.upsert_relationship(
        src_iri=f"{_IRI}Company/{src}", dst_iri=f"{_IRI}Company/{dst}",
        predicate=EDGES[edge.schema][2], properties=props,
        valid_from=edge.valid_from, valid_to=edge.valid_to)


def edge_iri(src: str, predicate: str, dst: str) -> str:
    """Addressable event row: src + predicate + dst."""
    return f"{_IRI}Relationship/{src}-{predicate}-{dst}"


# ── pass 3: resolve and emit ─────────────────────────────────


def resolve_orgs(entities, wanted: set[str] | None, profile: Profile, *,
                 resolver=None, client=None) -> tuple[list[Org], list[Resolved]]:
    """Pass 3: every kept legal entity (or only ``wanted`` ids), resolved."""
    orgs: list[Org] = []
    resolved: list[Resolved] = []
    t0 = time.time()
    for entity in entities:
        if entity.get("schema") not in ORG_SCHEMATA:
            continue
        if wanted is not None and entity["id"] not in wanted:
            continue
        if person_like(entity, profile):
            continue
        org = org_from_entity(entity, profile)
        orgs.append(org)
        resolved.append(resolve_org(org, resolver=resolver, client=client,
                                    derived_vat=vat_hint(org, profile)))
        if len(orgs) % 5000 == 0:
            logger.info("  %d companies resolved (%.0f/s)", len(orgs),
                        len(orgs) / max(time.time() - t0, 1e-6))
    return orgs, resolved


def emit_all(emit, orgs: list[Org], resolved: list[Resolved], edges: list[Edge],
             dataset: str) -> dict[str, int]:
    """New companies first, then every kept relationship."""
    ids: dict[str, str] = {}
    created: set[str] = set()
    for org, res in zip(orgs, resolved):
        ids[org.ftm_id] = res.gmr_id
        if res.created and res.gmr_id not in created:
            created.add(res.gmr_id)
            emit.upsert("UpsertCompany", iri=f"{_IRI}Company/{res.gmr_id}", domain="company",
                        payload=company_payload(org, res.gmr_id))
    written = 0
    for edge in edges:
        src, dst = ids.get(edge.src), ids.get(edge.dst)
        if not src or not dst or src == dst:
            continue
        predicate = EDGES[edge.schema][2]
        emit.upsert("UpsertRelationship", iri=edge_iri(src, predicate, dst), domain="company",
                    payload=edge_payload(edge, src, dst, dataset))
        written += 1
    return {"companies_created": len(created), "edges": written}


def tier_counts(resolved: list[Resolved]) -> dict[str, int]:
    """How each company was found or minted."""
    return dict(sorted(Counter(r.tier for r in resolved).items()))


# ── fetching ─────────────────────────────────────────────────


def opensanctions_url(name: str, client: httpx.Client) -> tuple[str, str]:
    """The entities.ftm.json URL and version of an OpenSanctions dataset."""
    resp = client.get(OPENSANCTIONS_INDEX.format(name=name), follow_redirects=True)
    resp.raise_for_status()
    index = resp.json()
    for res in index.get("resources") or ():
        if res.get("name") == "entities.ftm.json":
            return res["url"], str(index.get("version") or "")
    raise RuntimeError(f"{name}: no entities.ftm.json in the dataset index")


def download(url: str, dest: pathlib.Path, client: httpx.Client) -> None:
    """Stream a (large) export to disk."""
    with client.stream("GET", url, follow_redirects=True) as resp:
        resp.raise_for_status()
        with open(dest, "wb") as out:
            for chunk in resp.iter_bytes(1 << 20):
                out.write(chunk)
    logger.info("downloaded %s (%.0f MB)", url, dest.stat().st_size / 1e6)


# ── CLI ──────────────────────────────────────────────────────


def log_stats(dataset: str, stats: Stats) -> None:
    """What the first two passes kept and dropped."""
    logger.info("%s: %d entities; dropped %d persons + %d sole traders/untyped; %d legal "
                "entities; relationships kept %d %s, dropped %d touching a person, %d with an "
                "endpoint outside the file; skipped schemata %s",
                dataset, stats.entities, stats.persons, stats.person_like, stats.orgs,
                stats.edges_kept, dict(stats.kept_by_schema), stats.edges_person,
                stats.edges_unknown_endpoint, dict(stats.skipped_schemata))


def emit_to_log(orgs: list[Org], resolved: list[Resolved], edges: list[Edge],
                dataset: str) -> dict[str, int]:
    """One batch on the event log."""
    from fontem_events import EventLog  # pylint: disable=import-outside-toplevel
    log = EventLog.from_env()
    try:
        with log.batch(uuid.uuid4(), producer=PRODUCER, chunk=1000) as emit:
            return emit_all(emit, orgs, resolved, edges, dataset)
    finally:
        log.close()


def run(path: pathlib.Path, dataset: str, *, only_linked: bool | None = None,
        dry_run: bool = False) -> dict:
    """Classify, collect, resolve and (unless dry-run) emit one file.
    ``only_linked`` None means the dataset profile decides."""
    profile = PROFILES.get(dataset, Profile())
    if only_linked is None:
        only_linked = profile.only_linked
    stats = Stats()
    edges = collect_edges(read_entities(path),
                          classify(read_entities(path), profile, stats), stats)
    log_stats(dataset, stats)
    wanted = ({e.src for e in edges} | {e.dst for e in edges}) if only_linked else None
    with httpx.Client(timeout=30) as client:
        orgs, resolved = resolve_orgs(read_entities(path), wanted, profile, client=client)
    tiers = tier_counts(resolved)
    logger.info("resolved %d companies: %s", len(orgs), tiers)
    summary = {"orgs": len(orgs), "tiers": tiers, "edges_kept": stats.edges_kept}
    if dry_run or not orgs:
        return summary
    if sum(n for t, n in tiers.items() if t.endswith("_unresolved")) == len(resolved):
        logger.error("the consolidator answered no /resolve call; not emitting new ids blind")
        sys.exit(1)
    summary.update(emit_to_log(orgs, resolved, edges, dataset))
    logger.info("emitted %d new companies and %d relationships",
                summary["companies_created"], summary["edges"])
    return summary


def run_opensanctions(name: str, *, only_linked: bool | None, dry_run: bool) -> dict:
    """Download one OpenSanctions dataset's current export and run it."""
    with tempfile.TemporaryDirectory(prefix="ftm-") as tmp, \
            httpx.Client(timeout=httpx.Timeout(60, read=300), headers=HTTP_HEADERS) as client:
        url, version = opensanctions_url(name, client)
        logger.info("%s version %s", name, version)
        path = pathlib.Path(tmp) / "entities.ftm.json"
        download(url, path, client)
        summary = run(path, name, only_linked=only_linked, dry_run=dry_run)
    summary["version"] = version
    return summary


def main(argv=None) -> None:
    """CLI entry point. Several --dataset flags run one after another (the
    scheduled job lists them); one that fails does not stop the others,
    but the run exits non-zero so the run log records the failure."""
    parser = argparse.ArgumentParser(description="Load FtM datasets, company-only")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--dataset", action="append",
                     help="An OpenSanctions dataset name, e.g. lv_business_register; repeatable")
    src.add_argument("--file", type=pathlib.Path, help="A local FtM JSON-lines file")
    parser.add_argument("--dataset-name", help="The dataset a --file belongs to (profile, "
                        "provenance)")
    parser.add_argument("--only-linked", action="store_true", default=None,
                        help="Load only legal entities that own, control or direct another "
                             "(default: the dataset profile decides)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Classify and resolve, print the summary, emit nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.file:
        dataset = args.dataset_name or args.file.stem.split(".")[0]
        run(args.file, dataset, only_linked=args.only_linked, dry_run=args.dry_run)
        return
    failed = []
    for name in args.dataset:
        try:
            summary = run_opensanctions(name, only_linked=args.only_linked,
                                        dry_run=args.dry_run)
            logger.info("%s done: %s", name, summary)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("%s failed", name)
            failed.append(name)
    if failed:
        logger.error("failed datasets: %s", ", ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
