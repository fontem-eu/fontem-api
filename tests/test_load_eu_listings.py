"""Tests for the EU listings + ESEF financials loader.

Post-event-log: the loader emits one event-log batch covering
both listing/company upserts and a Begin/End-bracketed run of
UpsertFiling events for ESEF.
"""
import json
from pathlib import Path
from unittest.mock import MagicMock

from src.etl.load_eu_listings import (
    _filing_uuid,
    emit_financials,
    emit_listings,
    load_eu_listings,
)


def _mock_log():
    log = MagicMock()
    emit = MagicMock()
    log.batch.return_value.__enter__ = MagicMock(return_value=emit)
    log.batch.return_value.__exit__ = MagicMock(return_value=False)
    return log, emit


# ── emit_listings ────────────────────────────────────────────────────

def test_emit_listings_companies_and_listings():
    _log, emit = _mock_log()
    entities = {
        "ADYEN": {
            "lei": "724500973ODKK3IFQ447",
            "name": "Adyen N.V.",
            "country": "NL",
            "ticker": "ADYEN",
            "isin": "NL0012969182",
            "exchange": "AMS",
        },
        "NOTICKER": {
            "lei": "5493006IQ6OL2D9TZD89",
            "name": "Some Holding",
            "country": "NL",
            "ticker": None,
        },
    }
    companies, listings = emit_listings(emit, entities)
    assert companies == 2
    assert listings == 1
    types = [c.args[0] for c in emit.upsert.call_args_list]
    # Adyen company, Adyen listing, NoTicker company.
    assert types == ["UpsertCompany", "UpsertListing", "UpsertCompany"]


def test_a_listing_claims_no_currency_from_its_filers_country():
    """A filer's country doesn't say which currency a listing trades in
    (London quotes in pence, and dollar lines exist); the price source
    says it per listing."""
    _log, emit = _mock_log()
    entities = {
        "GB1": {
            "lei": "724500973ODKK3IFQ44A",
            "name": "Brit Plc", "country": "GB",
            "ticker": "BRIT", "exchange": "LSE", "isin": "GB0030913577",
        },
    }
    emit_listings(emit, entities)
    listing_payload = emit.upsert.call_args_list[1].kwargs["payload"]
    assert "currency" not in listing_payload


def test_emit_listings_falls_back_to_name_country_when_no_lei():
    """No-LEI entries get a deterministic gmr_id from name+country
    so re-runs land on the same Company."""
    _log, emit = _mock_log()
    entities = {
        "X": {"lei": "", "name": "No-LEI Co", "country": "FR"},
    }
    emit_listings(emit, entities)
    payload = emit.upsert.call_args.kwargs["payload"]
    # Normalised on the way out — this asserted "FR" before, which
    # pinned the alpha-2 drift rather than the fallback this test is
    # actually about.
    assert payload["country"] == "FRA"
    assert "lei" not in payload  # builder drops Nones
    assert payload["gmr_id"]


# ── emit_financials ──────────────────────────────────────────────────

def _make_summaries(tmp_path: Path, *, lei: str, years: list[int]) -> Path:
    summaries_dir = tmp_path / "summaries"
    summaries_dir.mkdir()
    doc = {
        "lei": lei,
        "filings": [
            {"year": y, "revenue": 1000 * y, "net_income": 50 * y}
            for y in years
        ],
    }
    (summaries_dir / f"{lei}.json").write_text(json.dumps(doc))
    return summaries_dir


def test_emit_financials_one_upsert_per_filing(tmp_path: Path):
    summaries_dir = _make_summaries(
        tmp_path, lei="724500973ODKK3IFQ447", years=[2022, 2023],
    )
    _log, emit = _mock_log()
    n = emit_financials(emit, summaries_dir)
    assert n == 2
    # No Begin/End — only UpsertFiling events.
    assert emit.control.call_count == 0
    assert emit.upsert.call_count == 2
    assert all(c.args[0] == "UpsertFiling" for c in emit.upsert.call_args_list)


def test_emit_financials_noop_when_dir_missing(tmp_path: Path):
    """Missing summaries dir → no events emitted, not a crash."""
    _log, emit = _mock_log()
    n = emit_financials(emit, tmp_path / "does-not-exist")
    assert n == 0
    assert emit.control.call_count == 0
    assert emit.upsert.call_count == 0


def test_emit_financials_skips_summary_with_invalid_lei(tmp_path: Path):
    summaries_dir = tmp_path / "summaries"
    summaries_dir.mkdir()
    (summaries_dir / "broken.json").write_text(
        json.dumps({"lei": "TOOSHORT", "filings": [{"year": 2023, "revenue": 1}]})
    )
    _log, emit = _mock_log()
    n = emit_financials(emit, summaries_dir)
    assert n == 0
    assert emit.control.call_count == 0
    assert emit.upsert.call_count == 0


def test_filing_iri_deterministic():
    a = _filing_uuid("abc-123", 2023, "esef")
    b = _filing_uuid("abc-123", 2023, "esef")
    assert a == b


# ── load_eu_listings (end-to-end) ────────────────────────────────────

def test_load_eu_listings_one_batch_for_listings_and_filings(tmp_path: Path):
    """Listings and filings share a single log.batch() context — one
    event-log transaction, all-or-nothing."""
    esef_dir = tmp_path / "esef"
    esef_dir.mkdir()
    entities = {
        "X": {
            "lei": "724500973ODKK3IFQ447",
            "name": "Adyen N.V.", "country": "NL",
            "ticker": "ADYEN", "exchange": "AMS", "isin": "NL0012969182",
        },
    }
    (esef_dir / "eu_entities.json").write_text(json.dumps(entities))
    _make_summaries(esef_dir, lei="724500973ODKK3IFQ447", years=[2023])

    log, emit = _mock_log()
    res = load_eu_listings(log, esef_dir)
    assert res == {"companies": 1, "listings": 1, "filings": 1}
    # Exactly one batch context for the entire run.
    assert log.batch.call_count == 1
    # No control events — only upserts (Company, Listing, Filing).
    assert emit.control.call_count == 0


def test_emit_listings_skips_ticker_without_isin():
    """Pin the new contract: an entity carrying a ticker but no ISIN
    must NOT produce an ``UpsertListing``. Such Listings used to land
    as suspect (``isin=NULL`` on EU exchanges, ticker shape matching
    the legacy fabricator), and the OpenFIGI ``lei-reeval`` pass had
    to retire them on every cron run. The ``Company`` row still gets
    emitted so a later ISIN-carrying loader (OpenFIGI ``lei`` mode
    via the GLEIF bulk file) can attach the canonical Listing."""
    _log, emit = _mock_log()
    entities = {
        "ABC": {
            "lei": "LEI" + "0" * 17,
            "name": "Some Holding",
            "country": "DE",
            "ticker": "ABC",
            "exchange": "DE",
            "isin": None,        # ← the previously-buggy case
        },
    }
    companies, listings = emit_listings(emit, entities)
    assert companies == 1, "Company must still be emitted"
    assert listings == 0, (
        "Listing must NOT be emitted without an ISIN"
    )
    # Sanity: only the UpsertCompany call landed, no UpsertListing.
    call_types = [c.args[0] for c in emit.upsert.call_args_list]
    assert call_types == ["UpsertCompany"]


def test_emit_listings_isin_lands_on_the_payload():
    """When ISIN IS present, it must be passed through to the
    ``UpsertListing`` payload so the consolidator can key the
    Listing by ISIN downstream and ``lei-reeval`` doesn't flag it
    as a suspect ticker."""
    _log, emit = _mock_log()
    entities = {
        "ADYEN": {
            "lei": "724500973ODKK3IFQ447",
            "name": "Adyen N.V.",
            "country": "NL",
            "ticker": "ADYEN",
            "exchange": "AS",
            "isin": "NL0012969182",
        },
    }
    emit_listings(emit, entities)
    listing_call = next(
        c for c in emit.upsert.call_args_list
        if c.args[0] == "UpsertListing"
    )
    payload = listing_call.kwargs["payload"]
    assert payload["isin"] == "NL0012969182"
    assert payload["ticker"] == "ADYEN"


def test_esef_plausible_filing_year_bounds():
    import datetime  # pylint: disable=import-outside-toplevel
    from src.etl.load_eu_listings import _plausible_filing_year  # pylint: disable=import-outside-toplevel
    now = datetime.date.today().year
    assert _plausible_filing_year(2021) is True
    assert _plausible_filing_year(now + 2) is False
    assert _plausible_filing_year(1989) is False


# ── country codes are alpha-3 on the way out ─────────────────────────
#
# The graph's convention is alpha-3 everywhere — Authority, Contract,
# Lobbyist and the NUTS links all use it, and load_gleif normalises on
# write. This loader passed the upstream alpha-2 straight through, which
# made it the live source of a drift that three separate backfill
# scripts had been written to undo (since consolidated into
# backfill_country_alpha3) and which was still
# producing new alpha-2 rows the day this was fixed. A country code that
# does not match the convention silently misses every country join.

def _emitted_countries(entities):
    _log, emit = _mock_log()
    emit_listings(emit, entities)
    return [
        c.kwargs["payload"].get("country")
        for c in emit.upsert.call_args_list
        if c.args[0] == "UpsertCompany"
    ]


def test_alpha2_country_is_normalised_to_alpha3():
    assert _emitted_countries({
        "A": {"lei": "724500973ODKK3IFQ447", "name": "Adyen N.V.", "country": "NL"},
    }) == ["NLD"]


def test_alpha3_input_passes_through_unchanged():
    """Idempotent: the upstream feed may already be normalised, and a
    re-run must not mangle what it wrote last time."""
    assert _emitted_countries({
        "A": {"lei": "724500973ODKK3IFQ447", "name": "X", "country": "NLD"},
    }) == ["NLD"]


def test_an_unrecognised_country_becomes_null_not_junk():
    """Better an absent country than a code no join will match."""
    assert _emitted_countries({
        "A": {"lei": "724500973ODKK3IFQ447", "name": "X", "country": "ZZ"},
    }) == [None]
    assert _emitted_countries({
        "A": {"lei": "724500973ODKK3IFQ447", "name": "X"},
    }) == [None]


# ── currency and stale summaries ─────────────────────────────────────

MOTA_LEI = "549300L6RR1203WN9F57"


def _summary(path: Path, updated_at: str, filings: list[dict]) -> None:
    path.write_text(json.dumps({"lei": MOTA_LEI, "updated_at": updated_at,
                                "filings": filings}))


def _filings_emitted(emit) -> dict[int, dict]:
    return {c.kwargs["payload"]["year"]: c.kwargs["payload"]
            for c in emit.upsert.call_args_list if c.args[0] == "UpsertFiling"}


def test_a_filing_carries_the_currency_its_report_is_in(tmp_path: Path):
    summaries = tmp_path / "summaries"
    summaries.mkdir()
    _summary(summaries / "EGL.json", "2026-11-22T10:33:01+00:00",
             [{"year": 2024, "currency": "EUR", "revenue": 5_950_913_000.0},
              {"year": 2023, "currency": "eur", "revenue": 5_551_897_000.0}])
    _log, emit = _mock_log()
    emit_financials(emit, summaries)
    years = _filings_emitted(emit)
    assert years[2024]["currency"] == "EUR"
    assert "currency" not in years[2023]  # not an ISO code: no currency claimed


def test_the_newest_summary_of_a_filer_wins(tmp_path: Path):
    """Mota-Engil's March summary (MOTA.LS) beside its current one (EGL):
    the stale file sorted last and overwrote 2022 without a currency."""
    summaries = tmp_path / "summaries"
    summaries.mkdir()
    _summary(summaries / "EGL.json", "2026-11-22T10:33:01+00:00",
             [{"year": 2022, "currency": "EUR", "revenue": 3_804_258_000.0}])
    _summary(summaries / "MOTA.LS.json", "2026-03-26T12:22:16+00:00",
             [{"year": 2022, "revenue": 3_800_000_000.0},
              {"year": 2021, "revenue": 2_591_776_000.0}])
    _log, emit = _mock_log()
    assert emit_financials(emit, summaries) == 2
    years = _filings_emitted(emit)
    assert (years[2022]["revenue"], years[2022]["currency"]) == (3_804_258_000.0, "EUR")
    assert years[2021]["revenue"] == 2_591_776_000.0


def test_a_filing_carries_dividends_by_recipient_and_the_tagged_parent(tmp_path: Path):
    """The fetcher's wider summary reaches the event (event-schemas 0.33.0):
    LVMH 2024's dividends to owners and to minorities, and the chain its
    report names. A field the summary has but the Filing does not is left
    out, and the payload validates."""
    from fontem_event_schemas import validate  # pylint: disable=import-outside-toplevel
    summaries = tmp_path / "summaries"
    summaries.mkdir()
    _summary(summaries / "MC.PA.json", "2026-12-06T08:00:00+00:00",
             [{"year": 2024, "currency": "EUR", "revenue": 84_683_000_000.0,
               "dividends_paid_owners": 6_492_000_000.0, "dividends_paid_nci": 556_000_000.0,
               "income_taxes_paid": 5_531_000_000.0, "parent_name": "Christian Dior",
               "ultimate_parent_name": "Agache SCA", "legal_form": None,
               "a_field_the_filing_lacks": 1.0}])
    _log, emit = _mock_log()
    emit_financials(emit, summaries)
    payload = _filings_emitted(emit)[2024]
    assert (payload["dividends_paid_owners"], payload["dividends_paid_nci"]) == (
        6_492_000_000.0, 556_000_000.0)
    assert (payload["parent_name"], payload["ultimate_parent_name"]) == (
        "Christian Dior", "Agache SCA")
    assert "legal_form" not in payload
    assert "a_field_the_filing_lacks" not in payload
    validate("UpsertFiling", 1, payload)
