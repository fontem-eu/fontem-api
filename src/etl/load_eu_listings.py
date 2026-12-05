"""
EU Listings + ESEF Financials → events.entity_events
=========================================================
Reads ``eu_entities.json`` and ``summaries/*.json`` from the ESEF
data directory and emits events into the canonical log:

  * ``eu_entities.json`` → UpsertCompany (incremental upsert) plus
    UpsertListing per ticker (LISTED_AS edge materialised by sinks).
  * ``summaries/*.json`` → one UpsertFiling per (company, year).
    Idempotent on the deterministic Filing IRI; no Begin/End.

The two phases share one event-log batch so the run is atomic in
the log.

The ESEF path used to bracket itself with Begin/EndGraphReplace
against ``financials/esef`` for PUT-replace semantics. That pattern
turned out to be unsafe in prod (Neo4j sink OOMed accumulating the
whole bracket on 2026-06-06, also EDGAR + ESEF share the
FinancialYear label so a bracket flush on one wipes the other). We
emit incremental upserts now; stale retracted filings can be
cleaned up by a follow-up sweep if it ever becomes a problem.

Usage:
    python -m src.etl.load_eu_listings --esef-dir /esef-data/esef
"""

from __future__ import annotations


import argparse
import json
import datetime
import logging
import os
import re
import time
import uuid
from pathlib import Path

from fontem_event_schemas import builders
from fontem_events import EventLog
from src.etl.data_description import DataDescription
from src.services.location_service import LocationService

from . import gmr_id

DESCRIPTION = DataDescription(
    producer="load_eu_listings",
    label="EU Filings (ESEF)",
    theme="corporate",
    summary="EU listed companies and the financials in their annual reports.",
    entities=(
        "Company",
        "Listing",
        "FinancialYear",
    ),
    coverage=("Issuers filing under the EU single electronic format. Private companies are "
              "absent. Each FinancialYear carries a summary of the report: the main figures, "
              "dividends to the parent's owners and to non-controlling interests, tax paid, "
              "and the parent and ultimate parent the report names (as tagged text, not "
              "yet linked). Every other fact of the report is in the statistics warehouse "
              "(load_esef_facts, article store-filings)."),
    upstream="ESEF filings",
    update_freq="weekly",
    answers=(
        "Financials for an EU listed company",
        "How much did a listed group pay its own shareholders and its minority "
        "shareholders in dividends?",
        "Which parent does a listed company's report name?",
    ),
    use=("EU listed companies and the financials in their annual reports, for company profiles. "
         "ESEF filings are fetched from filings.xbrl.org to storage and loaded weekly into the "
         "graph."),
    references=(
        {
            "name": "filings.xbrl.org (ESEF annual financial reports)",
            "publisher": "XBRL International",
            "maintainer": ("filings@xbrl.org; filings come from each country's Officially "
                           "Appointed Mechanism"),
            "url": "https://filings.xbrl.org/",
            "licence": "No restrictions on how the data can be used",
            "licence_url": "https://filings.xbrl.org/docs/about",
        },
    ),
)


logger = logging.getLogger(__name__)

ESEF_FINANCIALS_GRAPH = "http://data.fontem.eu/graph/financials/esef"
SOURCE = "esef"


def _plausible_filing_year(year: int) -> bool:
    """Annual filings cannot report a future fiscal year. Guards against
    the occasional botched XBRL period-end (2039 / 2113 seen in the wild).
    Mirrors the data-quality assertion values.financialyear_year_range.
    """
    return 1990 <= year <= datetime.date.today().year + 1

# A summary's currency is the ISO 4217 code its report's amounts are in
# (esef-data-fetcher reads it from the report's units).
_ISO_CODE = re.compile(r"[A-Z]{3}")

_FILING_FIELDS = (
    "filing_date", "revenue", "gross_profit",
    "operating_income", "net_income", "eps",
    "total_assets", "equity", "cash_and_equivalents",
    "capex", "operating_cashflow", "free_cashflow",
    "total_liabilities", "current_assets",
    "current_liabilities", "inventory",
    "shares_outstanding", "long_term_debt",
    "interest_expense", "income_tax_expense",
    "depreciation_amortization",
    # The wider set (esef-data-fetcher #25, event-schemas 0.33.0): dividends
    # by recipient, tax paid, NCI, the balance sheet's main lines, and the
    # identity the report tags (its parent and ultimate parent included).
    "profit_before_tax", "profit_loss", "net_income_nci", "comprehensive_income",
    "eps_diluted", "income_taxes_paid", "current_tax_expense", "deferred_tax_expense",
    "dividends_paid_owners", "dividends_paid_nci", "dividends_paid_cash",
    "dividends_received", "employee_benefits_expense", "research_development_expense",
    "share_buybacks", "interest_paid", "finance_income", "cost_of_sales",
    "share_of_associates_profit", "proceeds_from_share_issue", "proceeds_from_borrowings",
    "acquisitions_of_subsidiaries", "disposals_of_subsidiaries",
    "equity_total", "noncontrolling_interests", "treasury_shares", "issued_capital",
    "retained_earnings", "goodwill", "intangible_assets", "property_plant_equipment",
    "noncurrent_assets", "noncurrent_liabilities", "short_term_borrowings",
    "lease_liabilities_noncurrent", "lease_liabilities_current",
    "deferred_tax_assets", "deferred_tax_liabilities", "shares_issued",
    "shares_outstanding_end",
    "reporting_entity_name", "parent_name", "ultimate_parent_name", "legal_form",
    "domicile", "country_of_incorporation", "registered_office",
    "principal_place_of_business",
)


def _gmr_id_for_entity(meta: dict, fallback_key: str) -> str:
    """LEI → gmr_id when present, else name+country fallback.
    Same rule the Neo4j-era loader used so the gmr_id is stable
    across re-runs."""
    lei = meta.get("lei", "")
    if len(lei) == 20:
        return str(gmr_id.from_lei(lei))
    return str(gmr_id.from_name(
        meta.get("country", "XX"),
        meta.get("name", fallback_key),
    ))


def emit_listings(emit, entities: dict) -> tuple[int, int]:
    """Emit UpsertCompany for every entity and UpsertListing for
    every entity that carries a ticker. Returns (companies, listings)."""
    companies = 0
    listings = 0
    for key, meta in entities.items():
        gid = _gmr_id_for_entity(meta, key)
        lei = meta.get("lei", "")
        emit.upsert(
            "UpsertCompany",
            iri=f"http://data.fontem.eu/id/Company/{gid}",
            domain="company",
            payload=builders.upsert_company(
                gmr_id=gid,
                lei=lei if len(lei) == 20 else None,
                name=meta.get("name") or None,
                # Upstream sends alpha-2; the graph's convention is
                # alpha-3, and load_gleif already normalises here. Left
                # raw, this loader was the live source of the alpha-2
                # drift the backfill scripts keep being written to undo.
                # to_alpha3 is idempotent, so alpha-3 input passes through.
                country=LocationService.to_alpha3(meta.get("country")) or None,
                active=True,
            ),
        )
        companies += 1

        ticker = meta.get("ticker")
        isin = meta.get("isin")
        # Require BOTH ticker and ISIN. Skipping ISIN-less rows lets
        # the OpenFIGI ``lei`` mode pick the company up later via its
        # bulk-file path (which always carries ISIN) instead of us
        # emitting a suspect Listing here that the consolidator's
        # lei-reeval pass has to retire on every cron run. The
        # ``Company`` row is still emitted above so the consolidator
        # has a target to attach a future Listing to; only the
        # ISIN-less Listing is skipped.
        if not ticker or not isin:
            continue
        emit.upsert(
            "UpsertListing",
            iri=f"http://data.fontem.eu/id/Listing/{ticker}",
            domain="listing",
            payload=builders.upsert_listing(
                ticker=str(ticker),
                company_gmr_id=gid,
                exchange=meta.get("exchange") or None,
                isin=isin,
                # No currency: the filer's country doesn't say which
                # currency a listing trades in (the old country table read
                # London's pence and dollar lines as GBP). The price source
                # says it per listing, and /listings reads it from there.
                active=True,
            ),
        )
        listings += 1
    return companies, listings


def _newest_filings(docs: list[dict]) -> dict[str, dict[int, dict]]:
    """Each filer's filings by year, the newest summary's where several
    summaries have the same year.

    A filer's summary file is named after its ticker, so a filer whose
    ticker changed has two (2026-11: 6,720 of 7,179 filers kept a March
    file beside the current one, e.g. Mota-Engil's MOTA.LS and EGL). The
    stale one sorted last and its figures, without a currency, overwrote
    the current ones."""
    out: dict[str, dict[int, dict]] = {}
    for doc in sorted(docs, key=lambda d: d.get("updated_at") or ""):
        years = out.setdefault(doc["lei"], {})
        for filing in doc.get("filings", []):
            if filing.get("year") is not None:
                years[int(filing["year"])] = filing
    return out


def _filing_payload(company_gmr: str, year: int, filing: dict) -> dict:
    """The UpsertFiling payload of one summary year: its figures, and its
    currency when that is an ISO 4217 code."""
    currency = filing.get("currency")
    return builders.upsert_filing(
        gmr_id=company_gmr,
        year=year,
        source=SOURCE,
        currency=currency if _ISO_CODE.fullmatch(currency or "") else None,
        **{k: filing[k] for k in _FILING_FIELDS if filing.get(k) is not None},
    )


def emit_financials(emit, summaries_dir: Path) -> int:
    """Emit one UpsertFiling event per (company, fiscal year) found
    in ``summaries_dir``, in the currency the report gives. Returns the
    total filing events emitted.

    Each event is independently MERGEable in the sinks. The Filing
    IRI is deterministic on (gmr_id, year, source), so re-runs are
    idempotent.
    """
    if not summaries_dir.exists():
        logger.warning("Summaries dir not found: %s", summaries_dir)
        return 0

    summaries = sorted(summaries_dir.glob("*.json"))
    docs: list[dict] = []
    for path in summaries:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("Skipping %s: %s", path.name, exc)
            continue
        lei = doc.get("lei")
        if not lei or len(lei) != 20:
            continue
        docs.append(doc)

    filings = 0
    filers = 0
    for lei, by_year in _newest_filings(docs).items():
        company_gmr = str(gmr_id.from_lei(lei))
        for year_int, filing in sorted(by_year.items()):
            if not _plausible_filing_year(year_int):
                continue
            emit.upsert(
                "UpsertFiling",
                iri=(
                    f"http://data.fontem.eu/id/Filing/"
                    f"{_filing_uuid(company_gmr, year_int, SOURCE)}"
                ),
                domain="financials/esef",
                payload=_filing_payload(company_gmr, year_int, filing),
            )
            filings += 1
        filers += 1
        if filers % 1000 == 0:
            logger.info(
                "  %d filers, %d filings",
                filers, filings,
            )

    logger.info(
        "ESEF: %d filings emitted for %d filers from %d files (%d had "
        "no LEI / unparseable summary)",
        filings, filers, len(docs), len(summaries) - len(docs),
    )
    return filings


def _filing_uuid(gmr_id_str: str, year: int, source: str) -> uuid.UUID:
    """Deterministic Filing IRI key — must match the sink renderers
    so re-runs land on the same IRI."""
    seed = f"filing:{gmr_id_str}:{year}:{source}"
    return uuid.uuid5(
        uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8"), seed,
    )


def load_eu_listings(log: EventLog, esef_dir: Path) -> dict:
    """Single batch covering listings + ESEF financials."""
    entities_path = esef_dir / "eu_entities.json"
    if not entities_path.exists():
        logger.error("eu_entities.json not found at %s", entities_path)
        return {"companies": 0, "listings": 0, "filings": 0}

    entities = json.loads(entities_path.read_text(encoding="utf-8"))
    logger.info("Loaded %d EU entities from %s", len(entities), entities_path)

    summaries_dir = esef_dir / "summaries"
    batch_id = uuid.uuid4()
    t0 = time.time()

    # Chunked: 18,017 per run. One round trip per 1000 rows
    # instead of per event (fontem-events 0.7.0).
    with log.batch(batch_id, producer="load_eu_listings", chunk=1000) as emit:
        companies, listings = emit_listings(emit, entities)
        filings = emit_financials(emit, summaries_dir)

    elapsed = time.time() - t0
    logger.info(
        "Done: %d companies, %d listings, %d filings in %.1fs",
        companies, listings, filings, elapsed,
    )
    return {
        "companies": companies, "listings": listings, "filings": filings,
    }


def main(argv=None):
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Emit EU listings + ESEF financials events",
    )
    parser.add_argument(
        "--esef-dir",
        default=os.environ.get("GMR_ESEF_DATA_DIR", "/esef-data/esef"),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    log = EventLog.from_env()
    try:
        load_eu_listings(log, Path(args.esef_dir))
    finally:
        log.close()


if __name__ == "__main__":
    main()
