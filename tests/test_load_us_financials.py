"""Tests for the US EDGAR financials loader.

The loader emits one ``UpsertFiling`` event per (company, year)
into the event log. No bracket — each event is independently
MERGE-able in the sinks.
"""
import json
from pathlib import Path
from unittest.mock import MagicMock

from src.etl.load_us_financials import _filing_uuid, load_us_financials


def _mock_log():
    log = MagicMock()
    emit = MagicMock()
    log.batch.return_value.__enter__ = MagicMock(return_value=emit)
    log.batch.return_value.__exit__ = MagicMock(return_value=False)
    return log, emit


def _seed_edgar_dir(tmp_path: Path, *, cik: int, years: list[int]) -> Path:
    """Lay out a minimal /edgar-data/full structure: company_tickers.json
    + a single CIK*.json with annual revenue facts for the requested years."""
    ref = tmp_path / "reference"
    ref.mkdir(parents=True)
    (ref / "company_tickers.json").write_text(
        '{"0": {"cik_str": ' + str(cik) + ', "ticker": "AAPL", "title": "Apple Inc."}}'
    )
    facts = tmp_path / "companyfacts"
    facts.mkdir()
    cik_padded = str(cik).zfill(10)
    units = [
        {"form": "10-K", "fp": "FY", "end": f"{y}-12-31", "val": 100000 + y}
        for y in years
    ]
    facts_doc = {
        "facts": {
            "us-gaap": {
                "Revenues": {"units": {"USD": units}},
            },
        },
    }
    (facts / f"CIK{cik_padded}.json").write_text(json.dumps(facts_doc))
    return tmp_path


def test_emits_one_upsert_filing_per_company_year(tmp_path: Path):
    edgar_dir = _seed_edgar_dir(tmp_path, cik=320193, years=[2022, 2023])
    log, emit = _mock_log()
    res = load_us_financials(log, edgar_dir)
    assert res == {"total": 2, "companies": 1, "skipped_validation": 0}
    # No Begin/End — only UpsertFiling events.
    assert emit.control.call_count == 0
    assert emit.upsert.call_count == 2
    assert all(c.args[0] == "UpsertFiling" for c in emit.upsert.call_args_list)


def test_filing_payload_carries_year_source_and_value(tmp_path: Path):
    edgar_dir = _seed_edgar_dir(tmp_path, cik=320193, years=[2023])
    log, emit = _mock_log()
    load_us_financials(log, edgar_dir)
    payload = emit.upsert.call_args.kwargs["payload"]
    assert payload["year"] == 2023
    assert payload["source"] == "edgar"
    assert payload["revenue"] == 100000 + 2023


def test_iri_is_deterministic_per_company_year_source():
    a = _filing_uuid("abc-123", 2023, "edgar")
    b = _filing_uuid("abc-123", 2023, "edgar")
    different = _filing_uuid("abc-123", 2023, "esef")
    assert a == b
    assert a != different


def test_skips_companies_without_known_cik(tmp_path: Path):
    """If a CIK*.json file has no matching ticker entry, the loader
    skips that company silently rather than emitting orphan filings."""
    edgar_dir = _seed_edgar_dir(tmp_path, cik=999999, years=[2023])
    # Replace tickers index so 999999 has no gmr_id mapping
    (edgar_dir / "reference" / "company_tickers.json").write_text("{}")
    log, emit = _mock_log()
    res = load_us_financials(log, edgar_dir)
    assert res == {"total": 0, "companies": 0, "skipped_validation": 0}
    assert emit.control.call_count == 0
    assert emit.upsert.call_count == 0


def test_skips_record_with_invalid_year_and_keeps_going(tmp_path: Path):
    """Bad EDGAR records (e.g. year=2113 from a corrupted 10-K) must
    not abort the whole sweep — the loader catches the schema-level
    EventValidationError, logs it, increments skipped_validation, and
    continues with the next record.
    """
    from fontem_event_schemas.validate import EventValidationError  # pylint: disable=import-outside-toplevel

    edgar_dir = _seed_edgar_dir(tmp_path, cik=320193, years=[2022, 2023])
    log, emit = _mock_log()

    # First UpsertFiling raises (simulates the year=2113 case), the
    # second one succeeds.
    emit.upsert.side_effect = [
        EventValidationError(
            "UpsertFiling", 1,
            ["year: 2113 is greater than the maximum of 2100"],
        ),
        None,
    ]

    res = load_us_financials(log, edgar_dir)
    assert res == {"total": 1, "companies": 1, "skipped_validation": 1}
    # Both attempts were made; only the second one counted as emitted.
    assert emit.upsert.call_count == 2
    assert emit.control.call_count == 0


def test_skips_implausible_future_year(tmp_path: Path):
    # 2099 is a botched XBRL period-end; the plausibility guard drops it
    # while keeping the valid year, so the sweep doesn't emit a future
    # FinancialYear. (See DQ assertion values.financialyear_year_range.)
    edgar_dir = _seed_edgar_dir(tmp_path, cik=320193, years=[2023, 2099])
    log, emit = _mock_log()
    load_us_financials(log, edgar_dir)
    years = [c.kwargs["payload"]["year"] for c in emit.upsert.call_args_list]
    assert years == [2023]


def test_plausible_filing_year_bounds():
    import datetime  # pylint: disable=import-outside-toplevel
    from src.etl.load_us_financials import _plausible_filing_year  # pylint: disable=import-outside-toplevel
    now = datetime.date.today().year
    assert _plausible_filing_year(2023) is True
    assert _plausible_filing_year(now + 1) is True
    assert _plausible_filing_year(now + 2) is False
    assert _plausible_filing_year(1989) is False


# ── one currency per year ────────────────────────────────────────────

FANGDD = Path(__file__).parent / "fixtures" / "edgar" / "CIK0001750593.json"


def _seed_real(tmp_path: Path) -> Path:
    """Fangdd Network Group's companyfacts (tests/fixtures/edgar), annual
    facts of the concepts the loader reads: every figure in CNY and again
    in USD for convenience."""
    ref = tmp_path / "reference"
    ref.mkdir(parents=True)
    (ref / "company_tickers.json").write_text(
        '{"0": {"cik_str": 1750593, "ticker": "DUO", "title": "Fangdd Network Group Ltd."}}')
    facts = tmp_path / "companyfacts"
    facts.mkdir()
    (facts / "CIK0001750593.json").write_bytes(FANGDD.read_bytes())
    return tmp_path


def test_a_year_reported_in_two_currencies_keeps_one(tmp_path: Path):
    log, emit = _mock_log()
    load_us_financials(log, _seed_real(tmp_path))
    years = {c.kwargs["payload"]["year"]: c.kwargs["payload"]
             for c in emit.upsert.call_args_list}
    fy24 = years[2024]
    assert fy24["currency"] == "CNY"
    assert (fy24["revenue"], fy24["net_income"], fy24["total_assets"]) == (
        339_104_000.0, 30_833_000.0, 731_189_000.0)
    assert fy24["eps"] == 3.45  # CNY per share, not the USD 0.47


def test_a_us_filer_is_in_dollars(tmp_path: Path):
    log, emit = _mock_log()
    load_us_financials(log, _seed_edgar_dir(tmp_path, cik=320193, years=[2023]))
    assert emit.upsert.call_args.kwargs["payload"]["currency"] == "USD"
