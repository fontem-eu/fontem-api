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
    have none): a name with a legal form is a company keyed by its name
    under the country BASE gives it (codPaisEntContrato: a Spanish "SL"
    is keyed in Spain, not Portugal);
    any other is a natural person, ``entity_kind = 'NATURAL_PERSON'``,
    keyed by name AND buyer -- two people of one name are never merged
    into one node. Named as the register names them, like any supplier
    (owner, 2026-12-02: no hiding for now).
  A winner carries its seat NUTS-3 and, on its edge, BASE's SME mark; a
  buyer announced here its type, main activity and seat.
- ``UpsertContract`` with ``source = 'base-pt'`` (fontem-event-schemas
  0.31.0): one per BASE contract, ``contract_key = 'base-pt:<idcontrato>'``,
  with winners, losing bidders, firms invited to tender and (from the
  modifications) subcontractors in ``parties``; the procedure's legal
  ground and regime; tenders per lot and the award criterion; the framework
  a call-off is placed under (``framework_id`` ``base-pt:<numAcordoQuadro>``,
  the framework's procedure id); the procedure notice (base_pt_companions:
  publication, tender deadline and period, links); and the execution and
  modification history, ``current_value`` being the price after the last
  modification. A price that is not one is withheld as TED's is
  (value_marks): negative or 0, or a record that names no winner.

A record whose events are unchanged since the last run is not emitted
again (the SHA-1 of its payloads, kept per year beside the raw files), so
the weekly re-pull of the last years only emits what IMPIC changed.

Notices are read from three years before the first contract year (a
procedure is opened before its contract is signed), modifications from the
first contract year to the latest file.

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
from pathlib import Path
from typing import Any, Iterable, Iterator

from fontem_event_schemas import builders

from src.etl import base_pt_companions, fetch_base_pt, gmr_id
from src.etl.base_pt_values import amount, iso_date, nif_valid, whole_number
from src.etl.cleaning.rules.names import has_legal_form
from src.etl.data_description import DataDescription
from src.etl.identifiers import canon_vat
from src.services.location_service import LocationService

log = logging.getLogger(__name__)

#: The run's outcome in a line, for the run log (src/etl/_run_wrapper.py).
LAST_SUMMARY: str | None = None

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
# BASE's own page furniture left in a party's name: "PEDRO ... https://www.base.gov.pt
# /base2-backoffice/images/icons/cross.png".
_URL = re.compile(r"https?://\S+")


@dataclass(frozen=True)
class Supplier:  # pylint: disable=too-many-instance-attributes  # a value record
    """A winner or bidder as the graph keys it."""
    gmr_id: str
    name: str
    country: str | None
    vat: str | None = None
    registered_as: str | None = None
    natural_person: bool = False
    nuts: str | None = None       # seat NUTS-3 (BASE gives it for winners)
    sme: bool | None = None       # BASE's SME mark on a winner: on its edge

    def event(self) -> tuple[str, str, str, dict]:
        identity: dict[str, Any] = {}
        if self.registered_as:
            identity["registered_as"] = self.registered_as
        if self.nuts:
            identity["nuts"] = self.nuts
        if self.natural_person:
            identity["entity_kind"] = "NATURAL_PERSON"
        payload = builders.upsert_company(
            gmr_id=self.gmr_id, name=self.name, country=self.country, vat=self.vat,
            active=True, identity=identity or None)
        return "UpsertCompany", f"{IRI}Company/{self.gmr_id}", "company", payload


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


def supplier(raw_nif: Any, name: str, buyer_nif: str | None,  # pylint: disable=too-many-return-statements
             country: str | None = None) -> Supplier | None:
    """Who a BASE supplier is, by what its NIF field holds (see module doc).
    ``country`` is BASE's alpha-3 code for the supplier, used where nothing
    else says where it is (no NIF, no VAT)."""
    country = (country or "").strip().upper() or None
    if country is not None and not re.fullmatch(r"[A-Z]{3}", country):
        country = None
    name = re.sub(r"\s+", " ", _URL.sub(" ", html.unescape(str(name or "")))).strip()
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
        return Supplier(gmr_id.from_name(country or "PRT", name), name, country)
    key = f"base-pt-person:{buyer_nif or '-'}:{name.upper()}"
    return Supplier(str(uuid.uuid5(gmr_id.GMR_NAMESPACE, key)), name, country or "PRT",
                    natural_person=True)


def _bidders(rec: dict) -> Iterator[tuple[str, str]]:
    """BASE lists every bidder as "NIF-Name"."""
    for entry in rec.get("concorrentes") or []:
        nif, _, name = str(entry).partition("-")
        yield nif.strip(), name.strip()


def _yes(raw: Any) -> bool | None:
    s = str(raw or "").strip().lower()
    return True if s == "sim" else (False if s in ("não", "nao") else None)


def parties(rec: dict, buyer_nif: str | None,
            mods: "Iterable[base_pt_companions.Modification]" = ()) -> list[tuple[Supplier, str]]:
    """Winners, then the bidders who did not win (one entry per supplier),
    then the firms invited to tender and the subcontractors a modification
    names (a winner can also have been invited: both are recorded)."""
    out: list[tuple[Supplier, str]] = []
    seen: set[str] = set()
    for party in rec.get("adjudicatarios") or []:
        s = supplier(party.get("nifEntContrato"), party.get("descEntContrato"), buyer_nif,
                     party.get("codPaisEntContrato"))
        if s and s.gmr_id not in seen:
            seen.add(s.gmr_id)
            nuts = str(party.get("NUTsCod") or "").strip() or None
            out.append((Supplier(s.gmr_id, s.name, s.country, s.vat, s.registered_as,
                                 s.natural_person, nuts=nuts,
                                 sme=_yes(party.get("adjudicatarioPME"))), "winner"))
    for nif, name in _bidders(rec):
        s = supplier(nif, name, buyer_nif)
        if s and s.gmr_id not in seen:
            seen.add(s.gmr_id)
            out.append((s, "named_tenderer"))
    for role, entries in (
        ("invited", ((e.get("NIPCEntidade"), e.get("Entidade"), e.get("AliasPais"))
                     for e in rec.get("entidadesConvidadas") or [] if isinstance(e, dict))),
        ("subcontractor", ((nif, name, None) for m in mods for nif, name in m.subcontractors)),
    ):
        seen_role: set[str] = set()
        for nif, name, country in entries:
            s = supplier(nif, name, buyer_nif, country)
            if s and s.gmr_id not in seen_role:
                seen_role.add(s.gmr_id)
                out.append((s, role))
    return out


def buyer_detail(rec: dict) -> dict[str, str | None]:
    """Type, main activity and seat of the first contracting entity."""
    for party in rec.get("adjudicante") or []:
        return {"authority_type": _text(party.get("tipoEntidade")),
                "main_activity": _text(party.get("atividadeEntidade")),
                "nuts": _text(party.get("NUTsCod"))}
    return {}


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


#: An HTML line break, with the spaces around it. BASE's portal lets buyers
#: type them into titles: 3,760 contracts in prod carried a raw "<br/>"
#: (2026-12-16), and no other tag. Only the break is replaced, so no other
#: text changes and no other record is sent again.
_LINE_BREAK = re.compile(r"\s*<br\s*/?>\s*", re.IGNORECASE)


def _text(raw: Any) -> str | None:
    if isinstance(raw, list):
        raw = "; ".join(str(x) for x in raw if x)
    s = _LINE_BREAK.sub(" ", html.unescape(str(raw or ""))).strip()
    return s or None


def _eu_funded(funding: str | None) -> bool | None:
    """BASE's TipoMEC names the Recovery and Resilience Plan (PRR) when the
    contract is funded by it; otherwise unknown, not "no"."""
    text = funding or ""
    return True if ("PRR" in text or "Recupera" in text) else None


def _positive(raw: Any) -> float | None:
    """A price BASE writes as 0 when it is not set."""
    value = amount(raw)
    return value if value else None


def _lots(rec: dict) -> tuple[int | None, str | None, str | None]:
    """(tenders received, award criterion, lot title) from the contract's
    lots: the most tenders any of its lots received; 'meat' when any lot was
    awarded on several criteria, 'price' when on one (BASE's single factor
    is the price: Monofator); the lots' names."""
    lots = [lot for lot in rec.get("Lotes") or [] if isinstance(lot, dict)]
    counts = [n for n in (whole_number(lot.get("NumPropostas")) for lot in lots) if n]
    kinds = {str(lot.get("criterioAdjudicacaoTipo") or "").strip().lower() for lot in lots}
    criterion = "meat" if "multifator" in kinds else ("price" if "monofator" in kinds else None)
    names = list(dict.fromkeys(t for t in (_text(lot.get("designacaoLote")) for lot in lots) if t))
    return (max(counts) if counts else None), criterion, ("; ".join(names) or None)


def _modifications(mods: "list[base_pt_companions.Modification]") -> dict[str, Any]:
    if not mods:
        return {}
    prices = [m.price for m in mods]
    last_price = next((v for v in reversed(prices) if v is not None), None)
    days = next((m.days for m in reversed(mods) if m.days is not None), None)
    return {"modification_count": len(mods),
            "modification_dates": [m.date for m in mods] if all(m.date for m in mods) else None,
            "modification_values": prices if any(v is not None for v in prices) else None,
            "modification_grounds": [m.ground for m in mods],
            "modified_execution_days": days, "current_value": last_price}


def value_marks(price: float | None, current: float | None, has_winner: bool) -> dict[str, Any]:
    """The contract's price as the graph counts it, held to the rules a TED
    award value is (contract_confidence): a record that names no winner
    awarded nothing (no_awarded_value; its bidders are kept); a price of 0 is
    non-disclosure (zero_value) and a negative one is a concession fee paid to
    the buyer or a sign error (concession_negative) -- both withheld, the
    estimate and base price kept. A restated value that is not positive is
    not one: the award value stands."""
    if not has_winner:
        return {"value_quality_flag": "no_awarded_value"}
    if price is not None and price <= 0:
        reason = "zero_value" if price == 0 else "concession_negative"
        return {"value_quality_flag": reason, "value_quarantined": True,
                "value_quarantine_reason": reason}
    return {"value_eur": price, "value_currency": "EUR" if price is not None else None,
            "current_value": current if current is not None and current > 0 else None}


def _notice(notice: "base_pt_companions.Notice | None") -> dict[str, Any]:
    if notice is None:
        return {}
    return {"notice_url": notice.url, "notice_publication_date": notice.published,
            "submission_deadline": notice.deadline, "submission_days": notice.days}


def contract_payload(rec: dict, authority_id: str | None,  # pylint: disable=too-many-locals
                     found: list[tuple[Supplier, str]],
                     notice: "base_pt_companions.Notice | None" = None,
                     mods: "list[base_pt_companions.Modification] | None" = None) -> dict:
    """The UpsertContract of one BASE record, with its procedure notice and
    modifications when the companion files have them."""
    rid = str(rec["idcontrato"])
    raw_procedure = _text(rec.get("tipoprocedimento"))
    winners = [s for s, role in found if role == "winner"]
    bids = list(_bidders(rec))
    funding = _text(rec.get("TipoMEC"))
    cpvs = [str(c.get("cpvID") or "")[:8] for c in rec.get("CPV") or [] if c.get("cpvID")]
    days = re.match(r"\d+", str(rec.get("prazoExecucao") or ""))
    tenders, criterion, lot_title = _lots(rec)
    framework = _text(rec.get("numAcordoQuadro"))
    detail = {**_notice(notice), **_modifications(mods or [])}
    marks = value_marks(amount(rec.get("precoContratual")), detail.pop("current_value", None),
                        bool(winners))
    return builders.upsert_contract(
        source=SOURCE, source_id=rid, contract_key=f"{SOURCE}:{rid}",
        source_procedure_id=_text(rec.get("idprocedimento")),
        title=_text(rec.get("objectoContrato")) or _text(rec.get("descContrato")),
        title_lang="pt", authority_id=authority_id,
        company_gmr_id=winners[0].gmr_id if winners else None,
        **marks,
        publication_date=iso_date(rec.get("dataPublicacao")),
        signed_date=iso_date(rec.get("dataCelebracaoContrato")),
        decision_date=iso_date(rec.get("dataDecisaoAdjudicacao")),
        cpv=cpvs[0] if cpvs else None, nuts=performance_nuts(rec), country="PRT",
        procedure_type=procedure_type(raw_procedure), procedure_type_raw=raw_procedure,
        contract_type=_text(rec.get("tipoContrato")),
        tenders_received=tenders or len(bids) or None,
        award_criterion_type=criterion, lot_title=lot_title,
        is_framework=bool(framework)
        or (raw_procedure or "").lower().startswith(_FRAMEWORK_CALL_OFF),
        framework_id=f"{SOURCE}:{framework}" if framework else None,
        framework_id_source=SOURCE if framework else None,
        framework_title=_text(rec.get("DescrAcordoQuadro")),
        eu_funded=_eu_funded(funding),
        funding_programme=funding,
        base_price_eur=_positive(rec.get("precoBaseProcedimento")),
        effective_price_eur=_positive(rec.get("PrecoTotalEfetivo")),
        estimated_value_eur=_positive(rec.get("precoEstimadoProc")),
        contract_status=_text(rec.get("estadoContrato")),
        notice_reference=_text(rec.get("nAnuncio")),
        execution_days=int(days.group(0)) if days else None,
        legal_basis=_text(rec.get("fundamentacao")),
        direct_award_reason=_text(rec.get("fundamentAjusteDireto")),
        legal_regime=_text(rec.get("regime")),
        is_centralised=_yes(rec.get("ProcedimentoCentralizado")),
        is_joint_procurement=_yes(rec.get("compraConjunta")),
        is_green=_yes(rec.get("ContratEcologico")),
        closing_date=iso_date(rec.get("dataFechoContrato")),
        end_reason=_text(rec.get("tipoFimContrato")),
        price_change_reason=_text(rec.get("CausasAlteraPreco")),
        duration_change_reason=_text(rec.get("CausasAlteraPrazo")),
        documents_url=_text(rec.get("linkPecasProc")) or (notice.documents_url if notice else None),
        **detail,
        parties=[builders.contract_party(company_gmr_id=s.gmr_id, name=s.name, role=role,
                                         sme=s.sme if role == "winner" else None)
                 for s, role in found] or None,
    )


def events_for(rec: dict, known_authorities: dict[str, str], new_authorities: set[str],
               notices: "dict[str, base_pt_companions.Notice] | None" = None,
               modifications: "dict[str, list[base_pt_companions.Modification]] | None" = None,
               ) -> list[tuple[str, str, str, dict]]:
    """Every event one BASE record yields, buyer and suppliers first.
    ``new_authorities`` collects the authorities emitted in this run, so a
    new buyer is announced once. ``notices`` / ``modifications`` are the
    companion indexes (base_pt_companions)."""
    nif, name = buyer(rec)
    aid = authority_id_for(nif, name, known_authorities)
    out: list[tuple[str, str, str, dict]] = []
    if aid and aid not in known_authorities.values() and aid not in new_authorities:
        new_authorities.add(aid)
        out.append(("UpsertAuthority", f"{IRI}Authority/{aid}", "authority",
                    builders.upsert_authority(authority_id=aid, name=name, country="PRT",
                                              national_id=nif, **buyer_detail(rec))))
    mods = (modifications or {}).get(str(rec.get("idcontrato") or ""), [])
    notice = (notices or {}).get(_text(rec.get("nAnuncio")) or "")
    found = parties(rec, nif, mods)
    out.extend(s.event() for s, _ in found)
    contract = contract_payload(rec, aid, found, notice, mods)
    out.append(("UpsertContract", f"{IRI}Contract/{contract['contract_key']}", "contract",
                contract))
    return out


def digest(events: list[tuple[str, str, str, dict]]) -> str:
    """The SHA-1 of a record's payloads: unchanged -> not emitted again. The
    buyer's announcement is left out: only the first record of a new buyer
    carries it, and only in the run that meets the buyer, so a digest with it
    changes by the next run though the record has not."""
    blob = json.dumps([e[3] for e in events if e[0] != "UpsertAuthority"],
                      sort_keys=True, ensure_ascii=False, default=str)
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
    ORDER BY n DESC, id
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
    notices: "dict[str, base_pt_companions.Notice] | None" = None,
    modifications: "dict[str, list[base_pt_companions.Modification]] | None" = None,
) -> dict[str, int]:
    """Emit one year's changed records; returns counts. A company or buyer
    is announced once per run (``announced``, shared across years): a
    supplier named on 1,000 contracts is one UpsertCompany, not 1,000."""
    announced = set() if announced is None else announced
    seen = state.load(year)
    new_authorities: set[str] = set()
    counts = {"records": 0, "emitted": 0, "unchanged": 0, "events": 0, "known_before": len(seen)}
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
        events = events_for(rec, known, new_authorities, notices, modifications)
        if seen.get(rid) == digest(events):
            counts["unchanged"] += 1
            continue
        pending.append((rid, events))
        if len(pending) >= chunk:
            flush()
    flush()
    state.save(year, seen)
    return counts


def shortfall(counts: dict[str, int]) -> str | None:
    """Why a year's file looks broken, or None. On 2026-12-13 IMPIC published
    9 of its 15 yearly files as 172 empty bytes; the next load read 0 records
    for those years and reported success. A year with no records, or with
    fewer than half the contracts already loaded from it, fails the run: the
    other years still load, and nothing is retracted for a short file."""
    read, before = counts.get("records", 0), counts.get("known_before", 0)
    if not read:
        return "no records"
    if before and read < before / 2:
        return f"{read} records, {before} loaded before"
    return None


def _files(dataset: str, dest: Path, years: Iterable[int],
           store: fetch_base_pt.RawStore | None) -> list[tuple[int, Path]]:
    """One dataset's yearly files within ``years``, fetched or from the cache."""
    years = list(years)
    out = []
    for file in fetch_base_pt.list_files(dataset, years=range(min(years), max(years) + 1)):
        if file.year is not None:
            out.append((file.year, fetch_base_pt.ensure(file, dest, store)[0]))
    return sorted(out)


def _contract_files(dest: Path, years: Iterable[int],
                    store: fetch_base_pt.RawStore | None) -> list[tuple[int, Path]]:
    return _files("contratos", dest, years, store)


def companions(dest: Path, first: int, last: int, store: fetch_base_pt.RawStore | None,
               ) -> tuple[dict, dict]:
    """The notice and modification indexes a run over first..last needs."""
    notices = base_pt_companions.notice_index(
        p for _, p in _files("anuncios", dest, range(max(2012, first - 3), last + 1), store))
    mods = base_pt_companions.modification_index(
        p for _, p in _files("modificacoes", dest, range(first, 2100), store))
    log.info("companions: %d notices, modifications of %d contracts", len(notices), len(mods))
    return notices, mods


def _known_authorities_from_env() -> dict[str, str]:  # pragma: no cover - wiring
    import os  # pylint: disable=import-outside-toplevel
    from neo4j import GraphDatabase  # pylint: disable=import-outside-toplevel
    driver = GraphDatabase.driver(os.environ["NEO4J_URI"],
                                  auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]))
    try:
        return load_known_authorities(driver)
    finally:
        driver.close()


def _output(dry_run: bool, store, cache: Path):  # pragma: no cover - wiring
    """(event log, emitted-record state): a dry run writes nowhere."""
    if dry_run:
        from src.etl.dry_run_log import DryRunEventLog  # pylint: disable=import-outside-toplevel
        return DryRunEventLog(), State(None, cache / "dry-run-state")
    from fontem_events import EventLog  # pylint: disable=import-outside-toplevel
    return EventLog.from_env(), State(store, cache)


def _args(argv: list[str] | None) -> argparse.Namespace:  # pragma: no cover - wiring
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--from", dest="first", type=int, default=2012)
    parser.add_argument("--to", dest="last", type=int, default=2100)
    parser.add_argument("--cache", type=Path, default=Path("/tmp/base-pt"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=None,
                        help="records per year (testing)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:  # pragma: no cover - wiring
    args = _args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    store = fetch_base_pt.RawStore.from_env()
    known = _known_authorities_from_env()
    event_log, state = _output(args.dry_run, store, args.cache)
    log.info("%d Portuguese authorities known by NIF", len(known))
    contracts = _contract_files(args.cache, range(args.first, args.last + 1), store)
    notices, mods = companions(args.cache, args.first, max(y for y, _ in contracts), store)
    announced: set[str] = set()
    broken = []
    for year, path in contracts:
        counts = load_year(path, year, event_log, state, known, limit=args.limit,
                           announced=announced, notices=notices, modifications=mods)
        log.info("%d: %s", year, counts)
        problem = None if args.limit else shortfall(counts)
        if problem:
            broken.append(f"{year} ({problem})")
    print(getattr(event_log, "counts", ""), file=sys.stderr)
    if broken:
        global LAST_SUMMARY  # pylint: disable=global-statement
        LAST_SUMMARY = "broken source files: " + ", ".join(broken)
        log.error("BASE: %s", LAST_SUMMARY)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
