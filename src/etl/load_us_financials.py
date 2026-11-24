"""
US EDGAR Financials → events.entity_events
==========================================
Reads ``companyfacts/*.json`` and emits one ``UpsertFiling`` event
per (company, year) into the event log. The Filing IRI is
deterministic on (gmr_id, year, source), so re-runs land on the
same subject and the sinks idempotently overwrite.

We used to bracket the stream with ``BeginGraphReplace`` /
``EndGraphReplace``, giving Virtuoso PUT-replace semantics and the
Neo4j sink a DETACH-DELETE/MERGE flow. That pattern collapsed
under its own weight in prod 2026-06-07: the Neo4j sink
accumulates the whole bracket in memory before flushing, 130k
filings ≈ 650 MiB on a 1 Gi pod = OOMKilled mid-bracket, and the
EndGraphReplace landed in a fresh process with no Begin to match,
silently no-op'd. EDGAR + ESEF also share the FinancialYear label,
so even on a clean flush each loader's DETACH would wipe the
other source's data. Per-event MERGE has neither problem.

Trade-off: filings retracted upstream linger in the graph until a
follow-up cleanup pass removes them. For EDGAR retractions this is
rare and tolerable; the next iteration of an ETL refresh job can
prune stale (gmr_id, year, source) rows.

Usage:
    python -m src.etl.load_us_financials --edgar-dir /edgar-data/full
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
from collections import Counter
from pathlib import Path

from fontem_event_schemas import builders
from fontem_event_schemas.validate import EventValidationError
from fontem_events import EventLog
from src.etl.data_description import DataDescription

DESCRIPTION = DataDescription(
    producer="load_us_financials",
    label="US Financials (EDGAR)",
    theme="corporate",
    summary="Reported annual financials for US public companies.",
    entities=(
        "FinancialYear",
    ),
    coverage="Figures as filed with the SEC; no restatement reconciliation.",
    upstream="SEC EDGAR companyfacts",
    update_freq="weekly",
    answers=(
        "Revenue, assets or profit for a US company by year",
    ),
    use=("Reported annual financials of US listed companies, for company profiles. SEC EDGAR's "
         "XBRL company facts are fetched to storage and loaded weekly into the graph."),
    references=(
        {
            "name": "SEC EDGAR XBRL companyfacts API",
            "publisher": "U.S. Securities and Exchange Commission (SEC)",
            "url": "https://www.sec.gov/search-filings/edgar-application-programming-interfaces",
            "licence": ("Public information; may be copied or further distributed without the "
                        "SEC's permission"),
            "licence_url": "https://www.sec.gov/about/privacy-information",
            "citation": "Please consider appropriate citation to the SEC as the source.",
        },
    ),
)


logger = logging.getLogger(__name__)

SOURCE = "edgar"


def _plausible_filing_year(year: int) -> bool:
    """Annual filings cannot report a future fiscal year. Guards against
    the occasional botched XBRL period-end (2039 / 2113 seen in the wild).
    Mirrors the data-quality assertion values.financialyear_year_range.
    """
    return 1990 <= year <= datetime.date.today().year + 1

_ANNUAL_FORMS = {"10-K", "20-F", "40-F"}

# XBRL concept priority lists (first match wins per year)
_CONCEPT_MAP = {
    "revenue": [
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues", "SalesRevenueNet",
    ],
    "net_income": ["NetIncomeLoss", "ProfitLoss"],
    "gross_profit": ["GrossProfit"],
    "operating_income": ["OperatingIncomeLoss"],
    "total_assets": ["Assets"],
    "total_liabilities": ["Liabilities"],
    "equity": ["StockholdersEquity"],
    "eps": ["EarningsPerShareBasic", "EarningsPerShareDiluted"],
    "operating_cashflow": [
        "NetCashProvidedByUsedInOperatingActivities",
    ],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment"],
    "current_assets": ["AssetsCurrent"],
    "current_liabilities": ["LiabilitiesCurrent"],
    "shares_outstanding": [
        "CommonStockSharesOutstanding",
        "WeightedAverageNumberOfSharesOutstandingBasic",
    ],
    "long_term_debt": ["LongTermDebt", "LongTermDebtNoncurrent"],
    "cash_and_equivalents": [
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsAndShortTermInvestments",
    ],
    "interest_expense": ["InterestExpense", "InterestAndDebtExpense"],
    "income_tax_expense": ["IncomeTaxExpenseBenefit"],
    "depreciation_amortization": [
        "DepreciationDepletionAndAmortization",
        "DepreciationAndAmortization",
    ],
    "inventory": ["InventoryNet"],
}


_ISO_CODE = re.compile(r"[A-Z]{3}")


def _annual_values(usgaap: dict) -> dict[str, dict[str, dict[str, float]]]:
    """field -> year -> unit -> value, from the annual (FY) facts of each
    field's concepts. The first concept of a field wins over later ones; a
    later filing of a value wins over an earlier one."""
    raw: dict[str, dict[str, dict[str, float]]] = {}
    for field, concepts in _CONCEPT_MAP.items():
        merged: dict[str, dict[str, float]] = {}
        for concept in reversed(concepts):
            for unit, entries in usgaap.get(concept, {}).get("units", {}).items():
                for e in entries:
                    if e.get("form") not in _ANNUAL_FORMS or e.get("fp") != "FY":
                        continue
                    end, val = e.get("end", ""), e.get("val")
                    if end and val is not None:
                        merged.setdefault(end[:4], {})[unit] = float(val)
        if merged:
            raw[field] = merged
    return raw


def _year_currency(raw: dict, year: str) -> str | None:
    """The ISO 4217 code most of the year's amounts are in. A foreign filer
    gives many figures twice, in its own currency and translated to USD for
    convenience (Fangdd: CNY and USD); amounts in two currencies must not
    mix. A tie goes to the code first in alphabetical order, so the answer
    never depends on the order of the facts."""
    counts: Counter[str] = Counter(
        unit for by_year in raw.values() for unit in by_year.get(year, {})
        if _ISO_CODE.fullmatch(unit))
    if not counts:
        return None
    return min(counts, key=lambda code: (-counts[code], code))


def _extract_annual(facts_json: dict) -> list[dict]:
    """Extract annual financial data from a companyfacts JSON: per year,
    every amount in one currency (``currency``), EPS in that currency per
    share, share counts as shares."""
    usgaap = facts_json.get("facts", {}).get("us-gaap", {})
    raw = _annual_values(usgaap) if usgaap else {}
    all_years = {year for by_year in raw.values() for year in by_year}

    records = []
    for year_str in sorted(all_years, reverse=True)[:10]:
        year_i = int(year_str)
        if not _plausible_filing_year(year_i):
            continue
        currency = _year_currency(raw, year_str)
        units = ([currency, f"{currency}/shares"] if currency else []) + ["shares"]
        rec: dict = {}
        for field in _CONCEPT_MAP:
            by_unit = raw.get(field, {}).get(year_str, {})
            val = next((by_unit[u] for u in units if u in by_unit), None)
            if val is not None:
                rec[field] = val
        if rec:
            records.append({"year": year_i, "currency": currency, **rec})
    return records


def load_us_financials(  # pylint: disable=too-many-locals
    log: EventLog, edgar_dir: Path,
) -> dict:
    """Iterate companyfacts/*.json and emit one UpsertFiling event
    per (company, year). Each event is independently MERGEable in
    the sinks — no Begin/End bracket.

    Bad rows (year out of schema range, missing mandatory fields, junk
    XBRL values) are logged and skipped per-record — see the comment on
    EventValidationError below. We don't want one corrupt CIK to abort
    the whole 19k-company sweep.

    Returns ``{"total": <filings>, "companies": <distinct CIKs>,
                "skipped_validation": <bad records>}``."""
    facts_dir = edgar_dir / "companyfacts"
    tickers_path = edgar_dir / "reference" / "company_tickers.json"

    with open(tickers_path, encoding="utf-8") as f:
        tickers_data = json.load(f)

    from . import gmr_id  # pylint: disable=import-outside-toplevel
    cik_to_gmr: dict[str, str] = {}
    for _idx, info in tickers_data.items():
        cik_raw = info.get("cik_str", "")
        if not cik_raw:
            continue
        cik = str(cik_raw).zfill(10)
        cik_to_gmr[cik] = gmr_id.from_cik(cik)
    logger.info("Indexed %d CIK→gmr_id mappings", len(cik_to_gmr))

    batch_id = uuid.uuid4()
    companies_loaded = 0
    filings_emitted = 0
    skipped_validation = 0
    t0 = time.time()

    # Chunked: ~130,000 UpsertFiling per run. One round trip per 1000 rows
    # instead of per event (fontem-events 0.7.0).
    with log.batch(batch_id, producer="load_us_financials", chunk=1000) as emit:
        for filename in sorted(facts_dir.glob("CIK*.json")):
            cik_str = filename.stem.replace("CIK", "").lstrip("0").zfill(10)
            company_gmr = cik_to_gmr.get(cik_str)
            if not company_gmr:
                continue
            try:
                with open(filename, encoding="utf-8") as f:
                    facts = json.load(f)
            except (json.JSONDecodeError, OSError):
                continue
            records = _extract_annual(facts)
            if not records:
                continue
            for rec in records:
                year = rec.pop("year")
                try:
                    emit.upsert(
                        "UpsertFiling",
                        iri=(
                            f"http://data.fontem.eu/id/Filing/"
                            f"{_filing_uuid(company_gmr, year, SOURCE)}"
                        ),
                        domain="financials/edgar",
                        payload=builders.upsert_filing(
                            gmr_id=company_gmr,
                            year=year,
                            source=SOURCE,
                            **rec,
                        ),
                    )
                    filings_emitted += 1
                except EventValidationError as exc:
                    # EDGAR companyfacts contains the occasional junk
                    # record (year out of range, NaN values, etc — we
                    # saw 2113 in the wild from a botched 10-K). The
                    # schema rejects them at emit time; without this
                    # try/except a single bad CIK aborts the whole
                    # 19k-company sweep.
                    skipped_validation += 1
                    logger.warning(
                        "skipping bad filing CIK=%s year=%s: %s",
                        cik_str, year, exc,
                    )
            companies_loaded += 1
            if companies_loaded % 500 == 0:
                elapsed = time.time() - t0
                logger.info(
                    "  %d companies, %d filings (%.0f co/s)",
                    companies_loaded, filings_emitted,
                    companies_loaded / elapsed if elapsed else 0,
                )

    elapsed = time.time() - t0
    logger.info(
        "Done: %d filings for %d companies in %.1fs (%d skipped on validation)",
        filings_emitted, companies_loaded, elapsed, skipped_validation,
    )
    return {
        "total": filings_emitted,
        "companies": companies_loaded,
        "skipped_validation": skipped_validation,
    }


def _filing_uuid(gmr_id: str, year: int, source: str) -> uuid.UUID:
    """Deterministic Filing IRI key — matches the Virtuoso sink's
    renderer (gmr-virtuoso-sink/triples.py:render_upsert_filing).
    Re-runs on the same (gmr_id, year, source) land on the same
    IRI so PUT-replace semantics overwrite cleanly."""
    seed = f"filing:{gmr_id}:{year}:{source}"
    return uuid.uuid5(
        uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8"), seed,
    )


def main(argv=None):
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Emit UpsertFiling events for US EDGAR financials",
    )
    parser.add_argument(
        "--edgar-dir",
        default=os.environ.get(
            "GMR_EDGAR_LOCAL_DATA_DIR", "/edgar-data/full",
        ),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    log = EventLog.from_env()
    try:
        load_us_financials(log, Path(args.edgar_dir))
    finally:
        log.close()


if __name__ == "__main__":
    main()
