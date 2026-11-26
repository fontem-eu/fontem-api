"""BASE (Portugal's public-procurement register) contracts -> events.

Reads the yearly contract files fetch_base_pt keeps (dados.gov.pt bulk
files, cached by SHA-1; 2012 onwards) and emits, per contract:

- ``UpsertAuthority`` for a buyer the graph does not know yet. A buyer is
  looked up by NIF among existing authorities (TED stores it as
  ``national_id``), so a BASE contract and a TED contract of one buyer share
  its node; a new one is keyed by the NIF.
- ``UpsertCompany`` for every winner and every bidder who did not win:
  * a valid Portuguese NIF of a legal person -> the company the NIF names
    (``gmr_id.from_national_id('PRT', nif)``, ``vat`` ``PT<nif>``,
    ``registered_as`` the NIF), which the identifier rules join to the TED
    company with that VAT and the GLEIF record registered under that NIF;
  * a foreign VAT -> the company under that VAT;
  * no NIF (BASE withholds natural persons' NIFs, and foreign firms often
    have none): a name with a legal form is a company keyed by its name;
    any other is a natural person, ``entity_kind = 'NATURAL_PERSON'``,
    keyed by name AND buyer -- two people of one name are never merged
    into one node. ``name`` is the label "Pessoa singular" (the register's
    own term); the person's name is kept in ``private_name``, which no
    display surface renders, and is not repeated in the contract's parties.
- ``UpsertContract`` with ``source = 'base-pt'`` (fontem-event-schemas
  0.28.0): one per BASE contract, ``contract_key = 'base-pt:<idcontrato>'``,
  winners and losing bidders in ``parties``.

A record whose events are unchanged since the last run is not emitted
again (the SHA-1 of its payloads, kept per year beside the raw files), so
the weekly re-pull of the last years only emits what IMPIC changed.

usage: python -m src.etl.load_base_pt [--from 2012] [--to 2026] [--dry-run] [--limit N]
env: NEO4J_URI / NEO4J_USER / NEO4J_PASSWORD (read: buyers by NIF),
     the event log's (EventLog.from_env), BASE_RAW_* (fetch_base_pt)
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import html
import io
import json
import logging
import re
import sys
import uuid
import zipfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Iterator

from fontem_event_schemas import builders

from src.etl import fetch_base_pt, gmr_id
from src.etl.cleaning.rules.names import has_legal_form
from src.etl.data_description import DataDescription
from src.etl.identifiers import canon_vat
from src.services.location_service import LocationService

log = logging.getLogger(__name__)

DESCRIPTION = DataDescription(
    producer="load_base_pt",
    label="BASE Portugal contracts",
    theme="procurement",
    summary="Every public contract Portuguese public bodies registered in BASE, from 2012.",
    entities=("Contract", "Authority", "Company"),
    coverage=(
        "All contracts registered in Portugal's BASE portal since 2012, below and above EU "
        "thresholds, direct awards and framework call-offs included. Contracts also published "
        "on TED are linked to the TED contract and counted once. Natural persons who supply "
        "public bodies are held without their names being shown."),
    upstream="BASE (Portal dos Contratos Públicos), published by IMPIC on dados.gov.pt",
    update_freq="weekly",
    answers=(
        "Which companies won Portuguese public contracts, including direct awards",
        "What a Portuguese municipality or public body bought, from whom, for how much",
        "How often a Portuguese buyer awarded contracts without competition",
    ),
    use=("Each contract with its buyer, winners, losing bidders, price, dates, procedure and "
         "place. Read weekly from IMPIC's yearly bulk files on dados.gov.pt (cached, only "
         "changed files are downloaded), through the event log into the graph."),
    references=(
        {
            "name": "Contratos Públicos - Portal Base - IMPIC - Contratos de 2012 a 2026",
            "publisher": "IMPIC - Instituto dos Mercados Públicos, do Imobiliário e da Construção",
            "url": ("https://dados.gov.pt/datasets/"
                    "contratos-publicos-portal-base-impic-contratos-de-2012-a-2026"),
            "licence": "Public domain (other-pd), as published on dados.gov.pt",
        },
    ),
)

IRI = "http://data.fontem.eu/id/"
# What every natural-person supplier is called wherever a name is shown.
PERSON_LABEL = "Pessoa singular"
SOURCE = "base-pt"
PRODUCER = "load_base_pt"

# BASE's procedure names -> the eForms procedure codes TED contracts carry.
# Call-offs under a framework, exclusions and special regimes have no code;
# their BASE wording stays in procedure_type_raw.
PROCEDURE_TYPES = {
    "concurso público": "open",
    "concurso público simplificado": "open",
    "concurso limitado por prévia qualificação": "restricted",
    "concurso limitado por prévia qualificação simplificado": "restricted",
    "procedimento de negociação": "neg-w-call",
    "diálogo concorrencial": "comp-dial",
    "parceria para a inovação": "innovation",
}
_DIRECT = ("ajuste direto", "ajuste direto simplificado", "consulta prévia")
_FRAMEWORK_CALL_OFF = "ao abrigo de acordo-quadro"
# NIF first digits of natural persons (1-3) and non-resident persons (45).
_PERSON_NIF = re.compile(r"^(?:[123]|45)")
_DATE = re.compile(r"^(\d{2})/(\d{2})/(\d{4})")


@dataclass(frozen=True)
class Supplier:
    """A winner or bidder as the graph keys it."""
    gmr_id: str
    name: str
    country: str | None
    vat: str | None = None
    registered_as: str | None = None
    natural_person: bool = False

    @property
    def shown_name(self) -> str:
        return PERSON_LABEL if self.natural_person else self.name

    def event(self) -> tuple[str, str, str, dict]:
        identity: dict[str, Any] = {}
        if self.registered_as:
            identity["registered_as"] = self.registered_as
        if self.natural_person:
            identity["entity_kind"] = "NATURAL_PERSON"
            identity["private_name"] = self.name
        payload = builders.upsert_company(
            gmr_id=self.gmr_id, name=self.shown_name, country=self.country, vat=self.vat,
            active=True, identity=identity or None)
        return "UpsertCompany", f"{IRI}Company/{self.gmr_id}", "company", payload


def nif_valid(nif: str) -> bool:
    """A Portuguese NIF: nine digits, mod-11 check digit."""
    if not re.fullmatch(r"\d{9}", nif or ""):
        return False
    total = sum(int(d) * w for d, w in zip(nif[:8], range(9, 1, -1)))
    check = 11 - total % 11
    return int(nif[8]) == (0 if check >= 10 else check)


def iso_date(raw: Any) -> str | None:
    """BASE writes DD/MM/YYYY; ISO dates pass through."""
    s = str(raw or "").strip()
    if m := _DATE.match(s):
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return s[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", s) else None


def amount(raw: Any) -> float | None:
    """A BASE amount (ijson yields Decimal; strings use a decimal comma)."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float, Decimal)):
        return float(raw)
    s = str(raw).strip().replace(" ", "").replace("€", "")
    if not s:
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def procedure_type(raw: str | None) -> str | None:
    key = (raw or "").strip().lower()
    if key in PROCEDURE_TYPES:
        return PROCEDURE_TYPES[key]
    if key.startswith(_DIRECT):
        return "neg-wo-call"
    return None


def performance_nuts(rec: dict) -> str | None:
    """Where the work is done ("PT16G - Viseu Dão Lafões" -> PT16G)."""
    for entry in rec.get("NUTs") or []:
        code = str(entry).split(" ", 1)[0].strip()
        if len(code) >= 3 and code[:2].isalpha():
            return code
    return None


def supplier(raw_nif: Any, name: str, buyer_nif: str | None) -> Supplier | None:
    """Who a BASE supplier is, by what its NIF field holds (see module doc)."""
    name = re.sub(r"\s+", " ", html.unescape(str(name or ""))).strip()
    raw = re.sub(r"[\s.\-/]", "", str(raw_nif or "")).upper()
    digits = raw[2:] if raw.startswith("PT") else raw
    if nif_valid(digits):
        if _PERSON_NIF.match(digits):
            key = f"base-pt-person-nif:{digits}"
            return Supplier(str(uuid.uuid5(gmr_id.GMR_NAMESPACE, key)), name or "-",
                            "PRT", natural_person=True)
        return Supplier(gmr_id.from_national_id("PRT", digits), name or digits, "PRT",
                        vat=f"PT{digits}", registered_as=digits)
    if (vat := canon_vat(raw)) and not vat.startswith("PT"):
        country = LocationService.to_alpha3("GR" if vat[:2] == "EL" else vat[:2])
        return Supplier(gmr_id.from_vat(country or vat[:2], vat), name or vat, country, vat=vat)
    if not name or name == "-":
        return None
    if has_legal_form(name):
        return Supplier(gmr_id.from_name("PRT", name), name, None)
    key = f"base-pt-person:{buyer_nif or '-'}:{name.upper()}"
    return Supplier(str(uuid.uuid5(gmr_id.GMR_NAMESPACE, key)), name, "PRT",
                    natural_person=True)


def _bidders(rec: dict) -> Iterator[tuple[str, str]]:
    """BASE lists every bidder as "NIF-Name"."""
    for entry in rec.get("concorrentes") or []:
        nif, _, name = str(entry).partition("-")
        yield nif.strip(), name.strip()


def parties(rec: dict, buyer_nif: str | None) -> list[tuple[Supplier, str]]:
    """Winners, then the bidders who did not win (one entry per supplier)."""
    out: list[tuple[Supplier, str]] = []
    seen: set[str] = set()
    for party in rec.get("adjudicatarios") or []:
        s = supplier(party.get("nifEntContrato"), party.get("descEntContrato"), buyer_nif)
        if s and s.gmr_id not in seen:
            seen.add(s.gmr_id)
            out.append((s, "winner"))
    for nif, name in _bidders(rec):
        s = supplier(nif, name, buyer_nif)
        if s and s.gmr_id not in seen:
            seen.add(s.gmr_id)
            out.append((s, "named_tenderer"))
    return out


def buyer(rec: dict) -> tuple[str | None, str | None]:
    """(NIF, name) of the first contracting entity."""
    for party in rec.get("adjudicante") or []:
        nif = re.sub(r"\D", "", str(party.get("nifEntContrato") or ""))
        name = html.unescape(str(party.get("descEntContrato") or "")).strip()
        return (nif if nif_valid(nif) else None), (name or None)
    return None, None


def authority_id_for(nif: str | None, name: str | None, known: dict[str, str]) -> str | None:
    if nif and nif in known:
        return known[nif]
    if nif:
        return str(uuid.uuid5(gmr_id.GMR_NAMESPACE, f"base-pt-authority:{nif}"))
    if name:
        return str(uuid.uuid5(gmr_id.GMR_NAMESPACE, f"base-pt-authority-name:{name.upper()}"))
    return None


def _text(raw: Any) -> str | None:
    if isinstance(raw, list):
        raw = "; ".join(str(x) for x in raw if x)
    s = html.unescape(str(raw or "")).strip()
    return s or None


def _eu_funded(funding: str | None) -> bool | None:
    """BASE's TipoMEC names the Recovery and Resilience Plan (PRR) when the
    contract is funded by it; otherwise unknown, not "no"."""
    text = funding or ""
    return True if ("PRR" in text or "Recupera" in text) else None


def contract_payload(rec: dict, authority_id: str | None,
                     found: list[tuple[Supplier, str]]) -> dict:
    """The UpsertContract of one BASE record."""
    rid = str(rec["idcontrato"])
    raw_procedure = _text(rec.get("tipoprocedimento"))
    winners = [s for s, role in found if role == "winner"]
    bids = list(_bidders(rec))
    funding = _text(rec.get("TipoMEC"))
    cpvs = [str(c.get("cpvID") or "")[:8] for c in rec.get("CPV") or [] if c.get("cpvID")]
    days = re.match(r"\d+", str(rec.get("prazoExecucao") or ""))
    return builders.upsert_contract(
        source=SOURCE, source_id=rid, contract_key=f"{SOURCE}:{rid}",
        source_procedure_id=_text(rec.get("idprocedimento")),
        title=_text(rec.get("objectoContrato")) or _text(rec.get("descContrato")),
        title_lang="pt", authority_id=authority_id,
        company_gmr_id=winners[0].gmr_id if winners else None,
        value_eur=amount(rec.get("precoContratual")), value_currency="EUR",
        publication_date=iso_date(rec.get("dataPublicacao")),
        signed_date=iso_date(rec.get("dataCelebracaoContrato")),
        decision_date=iso_date(rec.get("dataDecisaoAdjudicacao")),
        cpv=cpvs[0] if cpvs else None, nuts=performance_nuts(rec), country="PRT",
        procedure_type=procedure_type(raw_procedure), procedure_type_raw=raw_procedure,
        contract_type=_text(rec.get("tipoContrato")),
        tenders_received=len(bids) or None,
        is_framework=bool(_text(rec.get("numAcordoQuadro")))
        or (raw_procedure or "").lower().startswith(_FRAMEWORK_CALL_OFF),
        eu_funded=_eu_funded(funding),
        funding_programme=funding,
        base_price_eur=amount(rec.get("precoBaseProcedimento")),
        effective_price_eur=amount(rec.get("PrecoTotalEfetivo")),
        contract_status=_text(rec.get("estadoContrato")),
        notice_reference=_text(rec.get("nAnuncio")),
        execution_days=int(days.group(0)) if days else None,
        parties=[builders.contract_party(company_gmr_id=s.gmr_id, name=s.shown_name, role=role)
                 for s, role in found] or None,
    )


def events_for(rec: dict, known_authorities: dict[str, str],
               new_authorities: set[str]) -> list[tuple[str, str, str, dict]]:
    """Every event one BASE record yields, buyer and suppliers first.
    ``new_authorities`` collects the authorities emitted in this run, so a
    new buyer is announced once."""
    nif, name = buyer(rec)
    aid = authority_id_for(nif, name, known_authorities)
    out: list[tuple[str, str, str, dict]] = []
    if aid and aid not in known_authorities.values() and aid not in new_authorities:
        new_authorities.add(aid)
        out.append(("UpsertAuthority", f"{IRI}Authority/{aid}", "authority",
                    builders.upsert_authority(authority_id=aid, name=name, country="PRT",
                                              national_id=nif)))
    found = parties(rec, nif)
    out.extend(s.event() for s, _ in found)
    contract = contract_payload(rec, aid, found)
    out.append(("UpsertContract", f"{IRI}Contract/{contract['contract_key']}", "contract",
                contract))
    return out


def digest(events: list[tuple[str, str, str, dict]]) -> str:
    """The SHA-1 of a record's payloads: unchanged -> not emitted again."""
    blob = json.dumps([e[3] for e in events], sort_keys=True, ensure_ascii=False,
                      default=str)
    return hashlib.sha1(blob.encode()).hexdigest()  # noqa: S324 -- change detection


def records(path: Path) -> Iterator[dict]:
    """The contracts of one yearly zip (a JSON array), streamed."""
    import ijson  # pylint: disable=import-outside-toplevel
    with zipfile.ZipFile(path) as z, z.open(z.namelist()[0]) as fh:
        yield from ijson.items(fh, "item")


class State:
    """Per year, the digest each contract was last emitted with -- in MinIO
    beside the raw files (``state/emitted-<year>.json.gz``), or a local
    directory when no store is configured."""

    def __init__(self, store: fetch_base_pt.RawStore | None, local_dir: Path) -> None:
        self._store, self._dir = store, local_dir

    def _key(self, year: int) -> str:
        return f"state/emitted-{year}.json.gz"

    def load(self, year: int) -> dict[str, str]:
        path = self._dir / self._key(year)
        if self._store is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                self._store.fetch_to(self._key(year), path)
            except Exception:  # noqa: BLE001  pylint: disable=broad-except
                return {}
        if not path.exists():
            return {}
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return json.load(fh)

    def save(self, year: int, digests: dict[str, str]) -> None:
        path = self._dir / self._key(year)
        path.parent.mkdir(parents=True, exist_ok=True)
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
            gz.write(json.dumps(digests, sort_keys=True).encode())
        path.write_bytes(buf.getvalue())
        if self._store is not None:
            sha1 = hashlib.sha1(buf.getvalue()).hexdigest()  # noqa: S324
            self._store.save(self._key(year), path, sha1)


def load_known_authorities(driver) -> dict[str, str]:
    """NIF -> authority_id of the Portuguese authorities the graph holds;
    where several carry one NIF, the one with most contracts."""
    query = """
    MATCH (a:Authority) WHERE a.country = 'PRT' AND a.national_id IS NOT NULL
    RETURN a.national_id AS nif, a.authority_id AS id, COUNT { (a)-[:AWARDED]->() } AS n
    ORDER BY n DESC
    """
    out: dict[str, str] = {}
    with driver.session(default_access_mode="READ") as session:
        for row in session.run(query):
            nif = re.sub(r"\D", "", str(row["nif"] or ""))
            if nif_valid(nif):
                out.setdefault(nif, row["id"])
    return out


def load_year(  # pylint: disable=too-many-arguments,too-many-locals
    path: Path, year: int, event_log, state: State, known: dict[str, str],
    *, limit: int | None = None, chunk: int = 500, announced: set[str] | None = None,
) -> dict[str, int]:
    """Emit one year's changed records; returns counts. A company or buyer
    is announced once per run (``announced``, shared across years): a
    supplier named on 1,000 contracts is one UpsertCompany, not 1,000."""
    announced = set() if announced is None else announced
    seen = state.load(year)
    new_authorities: set[str] = set()
    counts = {"records": 0, "emitted": 0, "unchanged": 0, "events": 0}
    pending: list[tuple[str, list]] = []

    def flush() -> None:
        if not pending:
            return
        sent = 0
        with event_log.batch(uuid.uuid4(), producer=PRODUCER) as emit:
            for _, events in pending:
                for event_type, iri, domain, payload in events:
                    if event_type != "UpsertContract" and iri in announced:
                        continue
                    announced.add(iri)
                    emit.upsert(event_type, iri=iri, domain=domain, payload=payload)
                    sent += 1
        for rid, events in pending:
            seen[rid] = digest(events)
        counts["events"] += sent
        counts["emitted"] += len(pending)
        pending.clear()

    for rec in records(path):
        if limit is not None and counts["records"] >= limit:
            break
        counts["records"] += 1
        rid = str(rec.get("idcontrato") or "")
        if not rid:
            continue
        events = events_for(rec, known, new_authorities)
        if seen.get(rid) == digest(events):
            counts["unchanged"] += 1
            continue
        pending.append((rid, events))
        if len(pending) >= chunk:
            flush()
    flush()
    state.save(year, seen)
    return counts


def _contract_files(dest: Path, years: Iterable[int],
                    store: fetch_base_pt.RawStore | None) -> list[tuple[int, Path]]:
    years = list(years)
    out = []
    for file in fetch_base_pt.list_files("contratos", years=range(min(years), max(years) + 1)):
        if file.year is not None:
            out.append((file.year, fetch_base_pt.ensure(file, dest, store)[0]))
    return sorted(out)


def main(argv: list[str] | None = None) -> None:  # pragma: no cover - wiring
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--from", dest="first", type=int, default=2012)
    parser.add_argument("--to", dest="last", type=int, default=2100)
    parser.add_argument("--cache", type=Path, default=Path("/tmp/base-pt"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=None,
                        help="records per year (testing)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    import os  # pylint: disable=import-outside-toplevel
    from neo4j import GraphDatabase  # pylint: disable=import-outside-toplevel
    from src.etl.dry_run_log import DryRunEventLog  # pylint: disable=import-outside-toplevel
    store = fetch_base_pt.RawStore.from_env()
    driver = GraphDatabase.driver(os.environ["NEO4J_URI"],
                                  auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]))
    try:
        known = load_known_authorities(driver)
    finally:
        driver.close()
    if args.dry_run:
        event_log = DryRunEventLog()
        state = State(None, args.cache / "dry-run-state")
    else:
        from fontem_events import EventLog  # pylint: disable=import-outside-toplevel
        event_log = EventLog.from_env()
        state = State(store, args.cache)
    log.info("%d Portuguese authorities known by NIF", len(known))
    announced: set[str] = set()
    for year, path in _contract_files(args.cache, range(args.first, args.last + 1), store):
        log.info("%d: %s", year, load_year(path, year, event_log, state, known,
                                           limit=args.limit, announced=announced))
    print(getattr(event_log, "counts", ""), file=sys.stderr)


if __name__ == "__main__":
    main()
