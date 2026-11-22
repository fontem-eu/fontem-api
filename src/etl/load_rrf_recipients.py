"""
RRF final recipients (Recovery and Resilience Scoreboard) → event log
=====================================================================
The Commission publishes, per member state, the 100 final recipients that
received the most money from the Recovery and Resilience Facility (Art. 25a
of Regulation 2021/241 as amended by REPowerEU). The list sits behind a Qlik
table on the Scoreboard's disbursements page. ``--fetch`` asks the Qlik
engine behind it for the same XLSX its "Export all" button gives
(``src/etl/rrf_scoreboard.py``; no browser), keeps the file in the archive
directory (``RRF_ARCHIVE_DIR``: in the cluster ``rrf/<namespace>/`` on the edgar-data
share, one per environment because they all mount the same export) and
loads it only when its rows differ from the last load (``loaded.json``
there). That is the monthly CronJob ``etl-rrf-recipients``. The export of
2026-11-22 is committed under ``src/etl/data/rrf/`` as the seed, and
``scripts/rrf_top100_export.cjs`` (Playwright) is the manual fallback.

Graph shape (the cohesion path, reused): one ``:Disclosure`` per recipient
per member state (``system='eu-rrf'``) with ``FILED_BY`` to the recipient's
``:Company`` and ``UNDER_PROGRAMME`` to that member state's recovery plan
(a ``:Programme`` ``FINANCED_BY`` the RRF ``:Fund``). Rows that share an
identification number in one member state (Finland lists 13 regional
offices under one business ID) become one disclosure with the amounts
summed and every published name kept.

Identity: the "Identification number (for legal persons)" column is a VAT
number in some member states and a registry number in others. A VAT is
derived where the national number maps onto it by rule (Belgian enterprise
number, Czech IČO, Finnish business ID, French SIREN, Hungarian tax number,
Swedish organisation number…); registry numbers (Austria, Estonia,
Lithuania, the Netherlands, Slovakia, German HRB entries…) stay national ids.
The consolidator's /resolve finds an existing company first (VAT, then
exact name + country; never a fuzzy candidate); otherwise a deterministic
id is minted from the VAT, else the national id, else the name. Only
newly minted companies get an
UpsertCompany, so an existing node's legal name is never overwritten by the
list's spelling.

Re-running with a newer export updates every disclosure in place
(``detail_snapshot_date`` says which export it came from). A recipient that
drops out of a later top-100 keeps its older snapshot date. Each disclosure
also carries its member state's totals in that export
(``detail_plan_total_eur``, ``detail_plan_recipients``,
``detail_plan_source_rows``): the data-quality checks compare the graph
against them, so an event the sink dropped shows up as a gap.

Usage:
    python -m src.etl.load_rrf_recipients --fetch            # the CronJob
    python -m src.etl.load_rrf_recipients --fetch --force    # reload unchanged rows
    python -m src.etl.load_rrf_recipients
    python -m src.etl.load_rrf_recipients --file /tmp/rrf_top100_2027-01-15.xlsx
    python -m src.etl.load_rrf_recipients --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import pathlib
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from urllib.parse import quote

import httpx

from src.etl import gmr_id
from src.etl._hooks import resolve_entity
from src.etl.cleaning.lookups import vat_prefix_for
from src.etl.data_description import DataDescription
from src.etl.identifiers import canon_vat
from src.etl.rrf_scoreboard import fetch_export, fingerprint

DESCRIPTION = DataDescription(
    producer="load_rrf_recipients",
    label="EU Recovery Fund recipients (RRF)",
    theme="influence",
    summary=("The organisations that received the most money from the EU's Recovery and "
             "Resilience Facility, the 100 largest in each member state."),
    entities=("Disclosure", "Company", "Programme", "Fund"),
    coverage=(
        "Only the 100 largest final recipients per member state, as each member state "
        "reported them to the Commission; smaller recipients and the money passed on by "
        "a recipient are not in it. Amounts are cumulative as of the export date. "
        "Natural persons are left out."
    ),
    upstream="European Commission, Recovery and Resilience Scoreboard",
    update_freq=("checked monthly; member states update the list twice a year"),
    answers=(
        "Which organisations received the most EU recovery-fund money in a country",
        ("How much Recovery and Resilience Facility money a company received, and for "
         "which measures"),
    ),
    use=("The 100 largest recipients of Recovery and Resilience Facility money in each member "
         "state, matched to companies: once a month the Scoreboard's \"Export all\" table is "
         "fetched, kept with its date, and read into the graph when it changed. Each recipient "
         "is a Disclosure (system 'eu-rrf', amount in detail_amount_eur) FILED_BY its Company "
         "and UNDER_PROGRAMME its member state's recovery plan, which is FINANCED_BY the RRF "
         "Fund."),
    references=(
        {
            "name": ("Recovery and Resilience Scoreboard: 100 largest final recipients per "
                     "country"),
            "publisher": ("European Commission, Directorate-General for Economic and Financial "
                          "Affairs"),
            "maintainer": ("Reported by the member states under Article 25a of Regulation (EU) "
                           "2021/241"),
            "url": ("https://ec.europa.eu/economy_finance/recovery-and-resilience-scoreboard/"
                    "disbursements.html?table=finalRecipientByCountry"),
            "licence": "European Commission legal notice: CC BY 4.0 unless otherwise indicated",
            "licence_url": "https://commission.europa.eu/legal-notice_en",
        },
    ),
)

logger = logging.getLogger(__name__)

PRODUCER = "load_rrf_recipients"
SYSTEM = "eu-rrf"
_IRI = "http://data.fontem.eu/id/"
DATA_DIR = pathlib.Path(__file__).resolve().parent / "data" / "rrf"
FUND_LABEL = "Recovery and Resilience Facility"

#: The Scoreboard names member states in English.
COUNTRY_TO_ALPHA3 = {
    "Austria": "AUT", "Belgium": "BEL", "Bulgaria": "BGR", "Croatia": "HRV",
    "Cyprus": "CYP", "Czechia": "CZE", "Denmark": "DNK", "Estonia": "EST",
    "Finland": "FIN", "France": "FRA", "Germany": "DEU", "Greece": "GRC",
    "Hungary": "HUN", "Ireland": "IRL", "Italy": "ITA", "Latvia": "LVA",
    "Lithuania": "LTU", "Luxembourg": "LUX", "Malta": "MLT", "Netherlands": "NLD",
    "Poland": "POL", "Portugal": "PRT", "Romania": "ROU", "Slovakia": "SVK",
    "Slovenia": "SVN", "Spain": "ESP", "Sweden": "SWE",
}

#: Member states whose published number is a registry number, never a VAT:
#: an Estonian registry code or a Lithuanian company code would match the
#: VAT regex once prefixed, but it is a different number.
REGISTRY_ONLY = frozenset({"AUT", "EST", "LTU", "NLD", "SVK"})

#: Cypriot registry numbers are printed with Greek capitals (ΗΕ = HE).
_GREEK_CAPS = str.maketrans("ΑΒΕΖΗΙΚΜΝΟΡΤΥΧ", "ABEZHIKMNOPTYX")

_HEADER = {
    "country": "Country",
    "recipient": "Recipient",
    "identification": "Identification number",
    "measures": "Associated measure(s)",
    "amount": "Amounts",
    "descriptions": "Recipient List Measure Descriptions",
}

#: Legal-form or organisation words: a row without an ID that carries none of
#: these and is shaped like "Firstname Lastname" is treated as a person.
_ORG_WORDS = re.compile(
    r"(?i)\b(ltd|limited|plc|gmbh|ag|sa|s\.a\.|spa|s\.p\.a|srl|bv|nv|oy|ab|as|a/s|kg|"
    r"se|sarl|sas|d\.o\.o|d\.d|s\.r\.o|a\.s|zrt|kft|ministry|ministerium|ministerie|"
    r"university|universit\w*|council|authority|agency|foundation|fund|bank|board|"
    r"office|department|institute|hospital|school|college|association|company|"
    r"centre|center|municipality|city|region|service|services)\b"
)
_PERSON_SHAPE = re.compile(r"^[A-ZÀ-Ý][a-zà-ÿ'\-]+( [A-ZÀ-Ý][a-zà-ÿ'\-]+){1,3}$")
_CVR_SUFFIX = re.compile(r"\s*\((?:CVR|VAT|IČO|OIB|NIF)\s*:?\s*[\w\s\-]+\)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class Identity:
    """What the published identification number tells us."""

    vat: str | None
    national_id: str | None

    @property
    def key(self) -> str | None:
        """The stable per-member-state key of a recipient, or None."""
        if self.vat:
            return f"VAT:{self.vat}"
        if self.national_id:
            return f"ID:{self.national_id}"
        return None


def _french_vat(siren: str) -> str:
    key = (12 + 3 * (int(siren) % 97)) % 97
    return f"FR{key:02d}{siren}"


def _derived_vat(alpha3: str, digits: str) -> str | None:
    """VATs that follow from a national number by a published rule."""
    rules = {
        "FRA": lambda d: _french_vat(d) if len(d) == 9 else None,
        "HUN": lambda d: f"HU{d[:8]}" if len(d) == 11 else None,
        "SWE": lambda d: f"SE{d}01" if len(d) == 10 else None,
        "CZE": lambda d: f"CZ{d.zfill(8)}" if len(d) <= 8 else None,
    }
    rule = rules.get(alpha3)
    return canon_vat(rule(digits) or "") if rule else None


def normalise_identifier(alpha3: str, raw: object) -> Identity:
    """Turn the published identification number into a VAT and/or a
    national id. Placeholders ("#", "1", "HR") give neither."""
    text = str(raw or "").strip().translate(_GREEK_CAPS).replace("$", "")
    if text.lower().startswith("registered charities number"):
        digits = re.sub(r"\D", "", text)
        return Identity(vat=None, national_id=f"CHY{digits}" if digits else None)
    compact = re.sub(r"[\s.\-/–]", "", text).upper()
    digits = re.sub(r"\D", "", compact)
    # "#", "HR", or a bare "1"/"47" (row numbers, not ids). A lettered
    # number stays: Cypriot company HE 622 is real.
    if not digits or (compact.isdigit() and len(compact) < 4):
        return Identity(vat=None, national_id=None)
    # German register entries keep the court: HRB 6609 Braunschweig.
    if re.match(r"^(HRA|HRB|VR|GNR|PR)\s*\d", text, re.IGNORECASE):
        return Identity(vat=None, national_id=re.sub(r"\s+", " ", text).upper())
    prefix = vat_prefix_for(alpha3) or ""
    bare = compact[len(prefix):] if prefix and compact.startswith(prefix) else compact
    if alpha3 == "SVK":
        bare = compact[2:] if compact.startswith("SK") else compact
    if alpha3 in REGISTRY_ONLY:
        return Identity(vat=None, national_id=bare)
    vat = (canon_vat(compact) or canon_vat(prefix + bare)
           or (_derived_vat(alpha3, digits) if bare.isdigit() else None))
    return Identity(vat=vat, national_id=None if vat else bare)


def looks_like_person(name: str, identity: Identity) -> bool:
    """A row with no usable ID whose name is shaped like a person's."""
    if identity.key or not name:
        return False
    return bool(_PERSON_SHAPE.match(name.strip())) and not _ORG_WORDS.search(name)


def clean_name(name: str) -> str:
    """The recipient's name without a trailing "(CVR: 12345678)"."""
    return _CVR_SUFFIX.sub("", " ".join(str(name or "").split())).strip()


def split_measures(raw: object) -> list[str]:
    """'• A, \\n• B' → ['A', 'B']."""
    parts = re.split(r"\n|•", str(raw or "").replace("_x000D_", ""))
    out: list[str] = []
    for part in parts:
        item = part.strip().strip(",;").strip()
        if item and item not in out:
            out.append(item)
    return out


@dataclass
class Recipient:  # pylint: disable=too-many-instance-attributes
    """One recipient in one member state, rows with the same ID folded."""

    alpha3: str
    country: str
    identity: Identity
    names: list[str] = field(default_factory=list)
    raw_ids: list[str] = field(default_factory=list)
    measures: list[str] = field(default_factory=list)
    descriptions: list[str] = field(default_factory=list)
    amount_eur: float = 0.0
    rows: int = 0

    @property
    def name(self) -> str:
        """The first published name, cleaned."""
        return clean_name(self.names[0]) if self.names else ""

    @property
    def key(self) -> str:
        """Per-member-state key: the identity, else the cleaned name."""
        return self.identity.key or f"NAME:{self.name.upper()}"

    def add(self, name: str, raw_id: str, measures: list[str], description: str,
            amount: float) -> None:
        """Fold one more source row into this recipient."""
        self.rows += 1
        self.amount_eur += amount
        for value, bag in ((name, self.names), (raw_id, self.raw_ids)):
            if value and value not in bag:
                bag.append(value)
        for measure in measures:
            if measure not in self.measures:
                self.measures.append(measure)
        description = (description or "").replace("_x000D_", "").strip()
        if description and description not in self.descriptions:
            self.descriptions.append(description)


@dataclass
class ParseStats:
    """What the parse kept and dropped."""

    rows: int = 0
    unknown_country: int = 0
    persons: int = 0
    no_amount: int = 0


def _column_index(header: tuple) -> dict[str, int]:
    found: dict[str, int] = {}
    for i, cell in enumerate(header):
        text = str(cell or "")
        for key, prefix in _HEADER.items():
            if key not in found and text.startswith(prefix):
                found[key] = i
    missing = {"country", "recipient", "identification", "amount"} - set(found)
    if missing:
        raise ValueError(f"RRF export is missing columns: {sorted(missing)}")
    return found


def parse_rows(rows, stats: ParseStats | None = None) -> list[Recipient]:
    """Fold export rows (header first) into recipients, in file order."""
    stats = stats if stats is not None else ParseStats()
    it = iter(rows)
    col = _column_index(next(it))
    folded: dict[tuple[str, str], Recipient] = {}
    for row in it:
        if not row or all(c in (None, "") for c in row):
            continue
        stats.rows += 1
        country = str(row[col["country"]] or "").strip()
        alpha3 = COUNTRY_TO_ALPHA3.get(country)
        if not alpha3:
            stats.unknown_country += 1
            logger.warning("unknown member state %r, row skipped", country)
            continue
        name = " ".join(str(row[col["recipient"]] or "").split())
        identity = normalise_identifier(alpha3, row[col["identification"]])
        if looks_like_person(name, identity):
            stats.persons += 1
            continue
        try:
            amount = float(row[col["amount"]])
        except (TypeError, ValueError):
            stats.no_amount += 1
            continue
        key = identity.key or f"NAME:{clean_name(name).upper()}"
        rec = folded.setdefault(
            (alpha3, key), Recipient(alpha3=alpha3, country=country, identity=identity))
        rec.add(
            name=name,
            raw_id=str(row[col["identification"]] or "").strip(),
            measures=split_measures(row[col["measures"]]) if "measures" in col else [],
            description=str(row[col["descriptions"]] or "") if "descriptions" in col else "",
            amount=amount,
        )
    return list(folded.values())


def read_xlsx(path: pathlib.Path) -> list[tuple]:
    """Every row of the export's first sheet."""
    import openpyxl  # pylint: disable=import-outside-toplevel
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        return list(book.worksheets[0].iter_rows(values_only=True))
    finally:
        book.close()


def snapshot_date_of(path: pathlib.Path) -> str | None:
    """The export date in a file named like rrf_top100_2026-11-22.xlsx."""
    match = re.search(r"(\d{4}-\d{2}-\d{2})", path.name)
    return match.group(1) if match else None


def latest_export(directory: pathlib.Path = DATA_DIR) -> pathlib.Path:
    """The newest dated export committed under src/etl/data/rrf/."""
    files = sorted(p for p in directory.glob("rrf_top100_*.xlsx") if snapshot_date_of(p))
    if not files:
        raise FileNotFoundError(f"no rrf_top100_YYYY-MM-DD.xlsx in {directory}")
    return files[-1]


# ── identity resolution ──────────────────────────────────────


_EXACT_TIERS = frozenset({"lei", "vat", "cik", "name_country"})


@dataclass
class Resolved:
    """A recipient's company id and how it was found."""

    gmr_id: str
    tier: str
    created: bool


def resolve_recipient(rec: Recipient, *, resolver=resolve_entity,
                      client: httpx.Client | None = None) -> Resolved:
    """An existing company via /resolve (VAT, then exact name + country;
    exact twins resolve to the LEI-bearing one), else a deterministic new
    id. Fuzzy candidates are never taken."""
    result = resolver(entity_type="Company", name=rec.name or None, country=rec.alpha3,
                      vat=rec.identity.vat, client=client)
    if result is not None and result.hint == "matched" and result.match is not None:
        return Resolved(result.match.gmr_id, result.match.tier, False)
    if result is not None and result.hint == "ambiguous" and result.candidates:
        # Several exact hits are twins of one organisation (a GLEIF record
        # and a TED or Kohesio spelling of it): take the LEI-bearing one,
        # else the first, rather than minting a third.
        exact = [c for c in result.candidates if c.tier in _EXACT_TIERS]
        if exact:
            pick = next((c for c in exact if c.lei), exact[0])
            return Resolved(pick.gmr_id, f"{pick.tier}_twins", False)
        # Fuzzy candidates are never taken. Against the shared graph
        # (2026-11-22) a dominant >= 0.90 candidate was the wrong body in 11
        # of 14 sampled rows (Spar Nord Bank -> LÅN & SPAR BANK, the Dutch
        # infrastructure ministry -> the finance ministry): a wrong link
        # pays a recipient's money to someone else, a new node only waits
        # for the consolidator's guarded lanes.
    unreachable = result is None
    if rec.identity.vat:
        gid, tier = gmr_id.from_vat(rec.alpha3, rec.identity.vat), "new_vat"
    elif rec.identity.national_id:
        gid, tier = gmr_id.from_national_id(rec.alpha3, rec.identity.national_id), "new_national_id"
    else:
        gid, tier = gmr_id.from_name(rec.alpha3, rec.name), "new_name"
    return Resolved(str(gid), tier + ("_unresolved" if unreachable else ""), True)


# ── emission ─────────────────────────────────────────────────


def fund_code() -> str:
    """The :Fund node of the RRF."""
    return str(gmr_id.from_name("EU", "rrf-fund:RRF"))


def plan_code(alpha3: str) -> str:
    """The :Programme node of one member state's recovery plan."""
    return str(gmr_id.from_name("EU", f"rrf-plan:{alpha3}"))


def disclosure_id(rec: Recipient) -> str:
    """Stable across exports: member state + VAT / national id / name."""
    return f"{rec.alpha3}:{rec.key}"


def disclosure_iri(rec: Recipient) -> str:
    """The event subject, built from the disclosure id (quoted once)."""
    return f"{_IRI}EuRrfDisclosure/{quote(disclosure_id(rec), safe='')}"


@dataclass(frozen=True)
class PlanTotals:
    """One member state's totals in an export, as the data-quality checks read them."""

    total_eur: float
    recipients: int
    source_rows: int


def plan_totals(recipients: list[Recipient]) -> dict[str, PlanTotals]:
    """Per member state: euros, recipients (after folding) and source rows."""
    out: dict[str, list] = {}
    for rec in recipients:
        acc = out.setdefault(rec.alpha3, [0.0, 0, 0])
        acc[0] += rec.amount_eur
        acc[1] += 1
        acc[2] += rec.rows
    return {a3: PlanTotals(round(t, 2), n, rows) for a3, (t, n, rows) in out.items()}


def disclosure_payload(rec: Recipient, company: str, snapshot_date: str | None,
                       plan: PlanTotals | None = None) -> dict:
    """The UpsertDisclosure payload for one recipient."""
    from fontem_event_schemas import builders  # pylint: disable=import-outside-toplevel
    details: dict[str, object] = {
        "amount_eur": round(rec.amount_eur, 2),
        "currency": "EUR",
        "country": rec.alpha3,
        "recipient_names": rec.names,
        "identification_number": "; ".join(rec.raw_ids) or None,
        "vat": rec.identity.vat,
        "national_id": rec.identity.national_id,
        "measures": rec.measures or None,
        "measure_description": "\n\n".join(rec.descriptions)[:4000] or None,
        "source_rows": rec.rows,
        "snapshot_date": snapshot_date,
        "programme_code": plan_code(rec.alpha3),
        "plan_total_eur": plan.total_eur if plan else None,
        "plan_recipients": plan.recipients if plan else None,
        "plan_source_rows": plan.source_rows if plan else None,
    }
    return builders.upsert_disclosure(
        system=SYSTEM,
        disclosure_id=disclosure_id(rec),
        company_gmr_id=company,
        disclosure_type="rrf-final-recipient",
        filed_date=snapshot_date,
        title=f"Recovery and Resilience Facility funding to {rec.name} ({rec.country})",
        details={k: v for k, v in details.items() if v not in (None, "", [])},
    )


def emit_plans(emit, recipients: list[Recipient]) -> int:
    """The RRF :Fund, one :Programme per member state, FINANCED_BY links."""
    from fontem_event_schemas import builders  # pylint: disable=import-outside-toplevel
    fcode = fund_code()
    emit.upsert("UpsertTaxonomyCode", iri=f"{_IRI}Fund/{fcode}", domain="rrf",
                payload=builders.upsert_taxonomy_code(system="fund", code=fcode, label=FUND_LABEL))
    countries = sorted({(r.alpha3, r.country) for r in recipients})
    for alpha3, country in countries:
        pcode = plan_code(alpha3)
        emit.upsert("UpsertTaxonomyCode", iri=f"{_IRI}Programme/{pcode}", domain="rrf",
                    payload=builders.upsert_taxonomy_code(
                        system="programme", code=pcode,
                        label=f"Recovery and Resilience Plan: {country}"))
        emit.upsert("UpsertRelationship", iri=f"{_IRI}Programme/{pcode}", domain="rrf",
                    payload=builders.upsert_relationship(
                        src_iri=f"{_IRI}Programme/{pcode}", dst_iri=f"{_IRI}Fund/{fcode}",
                        predicate="FINANCED_BY"))
    return len(countries)


def emit_recipients(emit, recipients: list[Recipient], resolved: list[Resolved],
                    snapshot_date: str | None) -> dict[str, int]:
    """One UpsertCompany per newly minted company, then every disclosure."""
    from fontem_event_schemas import builders  # pylint: disable=import-outside-toplevel
    created: set[str] = set()
    totals = plan_totals(recipients)
    for rec, res in zip(recipients, resolved):
        if res.created and res.gmr_id not in created:
            created.add(res.gmr_id)
            emit.upsert("UpsertCompany", iri=f"{_IRI}Company/{res.gmr_id}", domain="company",
                        payload=builders.upsert_company(
                            gmr_id=res.gmr_id, name=rec.name or None, country=rec.alpha3,
                            vat=rec.identity.vat))
        emit.upsert("UpsertDisclosure", iri=disclosure_iri(rec),
                    domain="eu_rrf",
                    payload=disclosure_payload(rec, res.gmr_id, snapshot_date,
                                               totals.get(rec.alpha3)))
    return {"companies_created": len(created), "disclosures": len(recipients)}


def _tier_counts(resolved: list[Resolved]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for res in resolved:
        counts[res.tier] = counts.get(res.tier, 0) + 1
    return dict(sorted(counts.items()))


def load_export(path: pathlib.Path) -> list[Recipient]:
    """Parse an export and log what was kept and dropped."""
    stats = ParseStats()
    recipients = parse_rows(read_xlsx(path), stats)
    logger.info("%s: %d rows → %d recipients in %d member states (dropped: %d unknown country, "
                "%d persons, %d without amount)", path.name, stats.rows, len(recipients),
                len({r.alpha3 for r in recipients}), stats.unknown_country, stats.persons,
                stats.no_amount)
    return recipients


# ── the monthly fetch ────────────────────────────────────────

#: Where the CronJob keeps every export it fetched and the record of the
#: last one it loaded (the edgar-data share in the cluster).
ARCHIVE_ENV = "RRF_ARCHIVE_DIR"
LOADED_MARKER = "loaded.json"


def last_loaded(archive: pathlib.Path) -> dict | None:
    """What the last successful load in this environment read, if any."""
    try:
        return json.loads((archive / LOADED_MARKER).read_text())
    except (FileNotFoundError, ValueError):
        return None


def record_loaded(archive: pathlib.Path, path: pathlib.Path, content: str,
                  recipients: list[Recipient]) -> None:
    """Remember a load, so next month's fetch can tell whether anything changed."""
    record = {
        "file": path.name,
        "fingerprint": content,
        "snapshot_date": snapshot_date_of(path),
        "loaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "recipients": len(recipients),
        "total_eur": round(sum(r.amount_eur for r in recipients), 2),
    }
    archive.mkdir(parents=True, exist_ok=True)
    tmp = archive / f".{LOADED_MARKER}.tmp"
    tmp.write_text(json.dumps(record, indent=1))
    tmp.replace(archive / LOADED_MARKER)


class ArchiveNotWritable(RuntimeError):
    """The archive directory is missing and cannot be made, or is read-only."""


def _check_writable(archive: pathlib.Path) -> None:
    """Fail before the export, not after it, when the archive is unusable.

    The edgar-data share's root belongs to uid 1000 and is not writable by
    the ETL's uid 65532, so each job's directory there is made once by hand
    (as lobbying/, petitions/, legislative/ and prices/ were): owner 1000,
    group 65532, mode 2775. The first shared run on 2026-11-22 died on
    exactly that, after the export had already been taken.
    """
    try:
        archive.mkdir(parents=True, exist_ok=True)
        probe = archive / ".write-probe"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        raise ArchiveNotWritable(
            f"{archive} is not writable by uid {os.getuid()} ({exc.strerror}). Create it on the "
            f"share as owner 1000, group 65532, mode 2775, like the other job directories "
            f"there.") from exc


def fetch_to_archive(archive: pathlib.Path, *, force: bool = False,
                     today: date | None = None, fetch=fetch_export
                     ) -> tuple[pathlib.Path | None, str]:
    """Export today's table into the archive. Returns (file, fingerprint);
    the file is None when its rows match the last load and ``force`` is off,
    in which case the export is not kept."""
    _check_writable(archive)
    stamp = (today or date.today()).isoformat()
    incoming = archive / f".incoming-{stamp}.xlsx"
    fetch(incoming)
    content = fingerprint(read_xlsx(incoming))
    previous = last_loaded(archive)
    if previous and previous.get("fingerprint") == content and not force:
        incoming.unlink()
        logger.info("the Scoreboard table is unchanged since %s (%s); nothing to load",
                    previous.get("snapshot_date"), previous.get("file"))
        return None, content
    dated = archive / f"rrf_top100_{stamp}.xlsx"
    incoming.replace(dated)
    return dated, content


def _resolve_all(recipients: list[Recipient]) -> list[Resolved]:
    """Resolve every recipient against the consolidator and log the tiers."""
    t0 = time.time()
    with httpx.Client(timeout=30) as client:
        resolved = [resolve_recipient(r, client=client) for r in recipients]
    logger.info("resolved in %.1fs: %s", time.time() - t0, _tier_counts(resolved))
    return resolved


def _source(args) -> tuple[pathlib.Path | None, str | None]:
    """The export to load and, when fetched, its fingerprint; (None, …) when a
    fetch found nothing new."""
    if args.fetch:
        return fetch_to_archive(args.archive_dir, force=args.force)
    return args.file or latest_export(), None


def main(argv=None) -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Emit the RRF top-100 recipients into the event log")
    parser.add_argument("--file", type=pathlib.Path,
                        help="An export (default: the newest under src/etl/data/rrf/)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Parse and resolve, print the summary, emit nothing")
    parser.add_argument("--fetch", action="store_true",
                        help="Export the current table from the Scoreboard into the archive "
                             "directory and load it if its rows changed since the last load")
    parser.add_argument("--archive-dir", type=pathlib.Path,
                        default=os.environ.get(ARCHIVE_ENV) or None,
                        help=f"Where fetched exports and {LOADED_MARKER} live "
                             f"(default: ${ARCHIVE_ENV})")
    parser.add_argument("--force", action="store_true",
                        help="With --fetch: load even when the rows match the last load")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.fetch and args.archive_dir is None:
        parser.error(f"--fetch needs --archive-dir or ${ARCHIVE_ENV}")
    path, content = _source(args)
    if path is None:
        return
    snapshot = snapshot_date_of(path)
    recipients = load_export(path)
    if not recipients:
        logger.error("nothing to load")
        sys.exit(1)

    resolved = _resolve_all(recipients)
    if args.dry_run:
        return
    if all(res.tier.endswith("_unresolved") for res in resolved):
        logger.error("the consolidator answered no /resolve call; not emitting new ids blind")
        sys.exit(1)

    from fontem_events import EventLog  # pylint: disable=import-outside-toplevel
    log = EventLog.from_env()
    try:
        with log.batch(uuid.uuid4(), producer=PRODUCER, chunk=1000) as emit:
            plans = emit_plans(emit, recipients)
            summary = emit_recipients(emit, recipients, resolved, snapshot)
    finally:
        log.close()
    logger.info("emitted %d plans, %d new companies, %d disclosures (snapshot %s)",
                plans, summary["companies_created"], summary["disclosures"], snapshot)
    if args.archive_dir is not None:
        record_loaded(args.archive_dir, path,
                      content or fingerprint(read_xlsx(path)), recipients)


if __name__ == "__main__":
    main()
