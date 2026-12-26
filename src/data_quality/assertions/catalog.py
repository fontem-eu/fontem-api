# pylint: disable=too-many-lines
"""Declarative data-quality assertion catalog.

Each :class:`Assertion` is one invariant we expect the served graph
(Neo4j) or the events store (Postgres) to satisfy. An assertion's
``query`` returns exactly one row; ``evaluate`` maps that row to
``(ok, observed)``.

Two severities, matching the agreed gate model:
  * ``block`` — keys / referential integrity / value sanity. A failure
    here means corrupt data; the runner exits non-zero (fails the Job).
  * ``warn``  — pipeline lag / freshness. A failure is an ops signal,
    not corruption; the runner reports it but still exits zero.

The catalog is plain Python (not YAML) so each ``evaluate`` is a real,
unit-testable callable. Every query is grounded in the live schema:
see ``apoc.meta.nodeTypeProperties`` for the property set per label.
"""
from __future__ import annotations

import calendar
import json
from collections.abc import Mapping
from datetime import date
from dataclasses import dataclass
from typing import Any, Callable

from src.data_quality.assertions.known_exceptions import (
    NOTICE_ON_TWO_CONTRACTS, cypher_list,
)

BLOCK = "block"
WARN = "warn"

# Families. The first three block; the last two warn.
KEYS = "keys"            # primary-key presence + uniqueness
REFS = "refs"            # referential integrity (relationships)
VALUES = "values"        # value sanity / domain ranges
PIPELINE = "pipeline"    # sink lag + dead-letter (events store)
FRESHNESS = "freshness"  # source recency (events store)
GOLDEN = "golden"        # known-true ground-truth facts (graph)
COVERAGE = "coverage"    # field-population coverage (graph)
ORACLE = "oracle"        # computed indicators validated vs published external figures
CONSISTENCY = "consistency"  # Neo4j <-> Virtuoso cross-store agreement (sampled)
GRAIN = "grain"          # Contract/Notice model integrity (label carries the grain)
LINGUISTICS = "linguistics"  # translation + embedding enrichment (graph)
RESOLUTION = "resolution"    # consolidator /resolve service correctness (live probes)
STATS = "stats"              # country datasets in the stats store (fontem_stats)

Evaluator = Callable[[Mapping[str, Any]], "tuple[bool, str]"]


#: One "<source>:" per register whose contracts the graph holds (contract_twins.
#: SOURCE_URLS names the same sources; a test keeps the two in step).
#: dead_letter rows for seqs a consumer passed while still in flight
#: (fontem-events 0.8.0, error 'gap: ...'): a record of what it stepped
#: over, replayed if it commits, not a failed event.
_NOT_GAP = "error NOT LIKE 'gap: %'"

REGISTER_KEY_PREFIXES = "['base-pt:', 'decp-fr:']"


@dataclass(frozen=True)
class Assertion:  # pylint: disable=too-many-instance-attributes
    id: str
    family: str
    title: str
    severity: str
    engine: str           # "cypher" | "sql"
    query: str
    evaluate: Evaluator
    rationale: str = ""


# --------------------------------------------------------------------------
# Evaluator factories — keep the catalog terse and the logic testable.
# Every query aliases its offending-row count to `violations` unless noted.
# --------------------------------------------------------------------------
def _trigger_guarded(column: str, inner: str) -> str:
    """As ``_esef_guarded``, over the triggers' queue (src/triggers), which
    the first run of etl-triggers creates."""
    return ("SELECT CASE WHEN to_regclass('events.trigger_task') IS NULL THEN 0 "
            f"ELSE (xpath('/row/c/text()', query_to_xml($q${inner}$q$, false, true, '')))[1]"
            f"::text::bigint END AS {column}")


def _esef_guarded(column: str, inner: str) -> str:
    """A one-column query of the stats store's esef schema that reads 0 where
    the schema does not exist yet: load_esef_facts creates it on its first
    run, and an environment it has not run in would otherwise error.
    query_to_xml runs ``inner`` only when esef.report exists."""
    return (f"SELECT CASE WHEN to_regclass('esef.report') IS NULL THEN 0 ELSE "
            f"(xpath('/row/{column}/text()', query_to_xml($q${inner}$q$, false, true, '')))"
            f"[1]::text::bigint END AS {column}")


#: load_amf_notices creates it on its first run (src/amf/store.py).
_AMF_NOTICE = "amf.notice"

#: load_ted_notices creates them on its first run (src/ted_notices/store.py).
_TED_NOTICE = "ted.notice"
_TED_SOURCE = "ted.source"

#: load_inpi_accounts creates it on its first run (src/inpi/accounts.py).
_INPI_ACCOUNT = "inpi.account"
_INFOFIN_UNIT = "infofin.unit"
_INFOFIN_EMITTED = "infofin.emitted"
_INFOFIN_FILE = "infofin.file"
_INFOFIN_READ = "infofin.doc_read"
_INFOFIN_SHARE_COUNT = "infofin.share_count"
_INFOFIN_BUYBACK = "infofin.buyback"
_INFOFIN_SHAREHOLDER = "infofin.shareholder_table"
#: src/inpi/accounts.py BAD_KEYS, written the same so its partial index answers.
_INPI_BAD_KEYS = "siren !~ '^[0-9]{9}$' OR date_cloture IS NULL"
#: Least share of public filings in a sample (measured: see the assertion).
_INPI_PUBLIC_FLOOR = 0.6
#: Most balance sheets in a sample whose totals differ by over 1%.
_INPI_UNBALANCED_MAX = 0.05


def _stats_guarded(table: str, columns: tuple[str, ...], inner: str) -> str:
    """As _esef_guarded, for any stats-store schema a loader creates on its
    first run, and with several columns: ``inner`` runs once, only when
    ``table`` exists; each column reads 0 where it does not."""
    picks = ", ".join(
        f"CASE WHEN x IS NULL THEN 0 ELSE (xpath('/row/{c}/text()', x))[1]::text::bigint END "
        f"AS {c}" for c in columns)
    return (f"SELECT {picks} FROM (SELECT CASE WHEN to_regclass('{table}') IS NULL THEN NULL "
            f"ELSE query_to_xml($q${inner}$q$, false, true, '') END AS x) guarded")


def zero_violations(label: str = "violations", total_key: str | None = None) -> Evaluator:
    """OK when row['violations'] == 0."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        v = int(row.get("violations") or 0)
        obs = f"{v} {label}"
        if total_key and row.get(total_key) is not None:
            obs += f" of {row[total_key]}"
        return v == 0, obs
    return _ev


def oracle_band(low: float, high: float, min_sample: int,
                label: str) -> Evaluator:
    """OK when an independently-computed rate lands inside the band an
    external authority publishes for the same indicator. Passes (with a
    note) when the sample is too thin to judge — we validate the
    computation, we don't manufacture a verdict from a handful of rows."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        sample = int(row.get("sample") or 0)
        if sample < min_sample:
            return True, (f"{label}: n={sample} < {min_sample} — too thin to "
                          f"validate against the published band [{low}, {high}]")
        rate = float(row.get("rate") or 0.0)
        ok = low <= rate <= high
        return ok, (f"{label}: rate={rate:.3f} vs published band "
                    f"[{low}, {high}] (n={sample})")
    return _ev


def le_threshold(key: str, threshold: int, label: str) -> Evaluator:
    """OK when row[key] <= threshold (used for lag / dead-letter counts)."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        v = int(row.get(key) or 0)
        return v <= threshold, f"{label}={v} (limit {threshold})"
    return _ev


def at_least(key: str, minimum: int, label: str) -> Evaluator:
    """OK when row[key] >= minimum (presence of a known-true fact)."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        v = int(row.get(key) or 0)
        return v >= minimum, f"{label}={v} (expected >= {minimum})"
    return _ev


def in_band(key: str, low: float, high: float, label: str) -> Evaluator:
    """OK when low <= row[key] <= high — a total a publisher states, where
    both a silent drop and a double count are the failure."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        v = float(row.get(key) or 0)
        return low <= v <= high, f"{label}={v:,.0f} (expected {low:,.0f}..{high:,.0f})"
    return _ev


def in_band_once_loaded(key: str, low: float, high: float, label: str) -> Evaluator:
    """As in_band, but an environment that has not loaded the source yet
    (row[key] == 0) passes: a loader switched on per environment would
    otherwise warn everywhere it is off. Its freshness check covers a
    load that never happens."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        v = float(row.get(key) or 0)
        if v == 0:
            return True, f"{label}: not loaded in this environment"
        return low <= v <= high, f"{label}={v:,.0f} (expected {low:,.0f}..{high:,.0f})"
    return _ev


def month_within_days(key: str, max_days: int, label: str) -> Evaluator:
    """OK when the month row[key] (YYYY-MM) ended at most max_days ago."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        period = row.get(key)
        if not period:
            return False, f"{label}: nothing loaded yet"
        year, month = int(str(period)[:4]), int(str(period)[5:7])
        end = date(year, month, calendar.monthrange(year, month)[1])
        age = (date.today() - end).days
        return age <= max_days, f"{label}: {period}, {age} days old (limit {max_days})"
    return _ev


def year_within(key: str, max_years: int, label: str) -> Evaluator:
    """OK when the year row[key] is at most max_years before this one."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        year = row.get(key)
        if year is None:
            return False, f"{label}: nothing loaded yet"
        age = date.today().year - int(year)
        return age <= max_years, f"{label}: {year}, {age} years back (limit {max_years})"
    return _ev


def year_within_once_loaded(key: str, max_years: int, label: str) -> Evaluator:
    """As year_within, but an environment that has not loaded the source
    (row[key] 0 or missing) passes, as in_band_once_loaded."""
    within = year_within(key, max_years, label)

    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        if not row.get(key):
            return True, f"{label}: not loaded in this environment"
        return within(row)
    return _ev


def date_within_days(key: str, max_days: int, label: str) -> Evaluator:
    """OK when the date row[key] (YYYY-MM-DD) is at most max_days ago."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        day = row.get(key)
        if not day:
            return False, f"{label}: nothing loaded yet"
        age = (date.today() - date.fromisoformat(str(day)[:10])).days
        return age <= max_days, f"{label}: {day}, {age} days old (limit {max_days})"
    return _ev


def max_ratio(limit: float, label: str) -> Evaluator:
    """OK when row['hits']/row['total'] <= limit. Empty population passes.

    The inverse of min_coverage: for a population that should stay SMALL,
    where a sudden rise is the regression."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        total = int(row.get("total") or 0)
        hits = int(row.get("hits") or 0)
        if total == 0:
            return True, f"{label}: no rows yet"
        ratio = hits / total
        return ratio <= limit, (
            f"{label}: {hits}/{total} ({ratio:.2%}, max {limit:.0%})")
    return _ev


def min_coverage(min_ratio: float, label: str) -> Evaluator:
    """OK when row['covered']/row['total'] >= min_ratio. Empty population
    (total 0) passes — nothing to cover yet."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        total = int(row.get("total") or 0)
        covered = int(row.get("covered") or 0)
        if total == 0:
            return True, f"{label}: no rows yet"
        ratio = covered / total
        return ratio >= min_ratio, f"{label}: {covered}/{total} ({ratio:.0%}, min {min_ratio:.0%})"
    return _ev


def at_most_share(limit: float, label: str) -> Evaluator:
    """``max_ratio`` for small limits, with row['detail'] as the example."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        total, hits = int(row.get("total") or 0), int(row.get("hits") or 0)
        share = hits / total if total else 0.0
        example = f": {row['detail']}" if hits and row.get("detail") else ""
        return share <= limit, f"{hits} of {total} {label} ({share:.2%}, max {limit:.1%}){example}"
    return _ev


def zero_with_detail(label: str = "stale") -> Evaluator:
    """OK when row['violations'] == 0; surfaces row['detail'] when not."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        v = int(row.get("violations") or 0)
        detail = row.get("detail") or ""
        obs = f"{v} {label}" + (f": {detail}" if v and detail else "")
        return v == 0, obs
    return _ev


def _resolution_row(row: Mapping[str, Any]) -> "tuple[int, int, float, str, str]":
    """Pull the consolidator runner's flattened /resolve row apart."""
    found = int(row.get("match_found") or 0)
    n = int(row.get("n_candidates") or 0)
    conf = float(row.get("top_confidence") or 0.0)
    tier = str(row.get("top_tier") or "")
    hint = str(row.get("hint") or "")
    return found, n, conf, tier, hint


def resolves_confidently(min_confidence: float, label: str) -> Evaluator:
    """OK when the resolver returned a direct match OR at least one
    candidate at/above ``min_confidence``. Accepting either shape keeps
    the assertion green both while a known duplicate makes the answer
    ambiguous (candidates only) and after a merge collapses it to a
    direct match."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        found, n, conf, _tier, hint = _resolution_row(row)
        ok = (found == 1 or n >= 1) and conf >= min_confidence
        return ok, (f"{label}: hint={hint} match_found={found} "
                    f"candidates={n} top_confidence={conf} "
                    f"(min {min_confidence})")
    return _ev


def no_confident_pair(max_confidence: float, label: str) -> Evaluator:
    """OK when the resolver refused to pair: no direct match, and any
    fuzzy candidates it floats stay below ``max_confidence``."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        found, n, conf, _tier, hint = _resolution_row(row)
        ok = found == 0 and (n == 0 or conf < max_confidence)
        return ok, (f"{label}: hint={hint} match_found={found} "
                    f"candidates={n} top_confidence={conf} "
                    f"(max {max_confidence})")
    return _ev


def resolves_via_tier(tier: str, min_confidence: float,
                      label: str) -> Evaluator:
    """OK when the resolver returned a DIRECT match through the given
    tier at/above ``min_confidence`` — hard-ID lookups must never come
    back ambiguous or downgraded to a name tier."""
    def _ev(row: Mapping[str, Any]) -> tuple[bool, str]:
        found, _n, conf, got_tier, hint = _resolution_row(row)
        ok = found == 1 and got_tier == tier and conf >= min_confidence
        return ok, (f"{label}: hint={hint} match_found={found} "
                    f"tier={got_tier or '-'} top_confidence={conf} "
                    f"(want tier={tier}, min {min_confidence})")
    return _ev


def _resolve_spec(**body: "str") -> str:
    """Serialise a consolidator-engine query: the runner POSTs ``body``
    to ``path`` and flattens the response into the evaluator's row."""
    return json.dumps({"path": "/resolve", "body": body}, sort_keys=True)


# The 24 EU official languages the enrichment rule targets — kept in
# sync with fontem-consolidator src/consolidator/clients/linguistics.py
# EU_OFFICIAL_LANGS (itself mirrored from fontem-linguistics
# src/domain/languages.py).
_EU_OFFICIAL_LANGS = [
    "bg", "cs", "da", "de", "el", "en", "es", "et", "fi", "fr", "ga", "hr",
    "hu", "it", "lt", "lv", "mt", "nl", "pl", "pt", "ro", "sk", "sl", "sv",
]
_NAME_LANG_LIST_CYPHER = (
    "[" + ", ".join(f"a.name_{code}" for code in _EU_OFFICIAL_LANGS) + "]"
)


# ISO-4217 codes we expect in TED contract values (EU + common global).
_ISO_4217 = [
    # Active ISO-4217 codes. TED contracts in third countries legitimately
    # carry non-EU currencies (e.g. XOF for West-African co-operation, AMD),
    # so this is the full active set rather than an EU-only allowlist.
    "AED", "AFN", "ALL", "AMD", "ANG", "AOA", "ARS", "AUD", "AWG", "AZN",
    "BAM", "BBD", "BDT", "BGN", "BHD", "BIF", "BMD", "BND", "BOB", "BRL",
    "BSD", "BTN", "BWP", "BYN", "BZD", "CAD", "CDF", "CHF", "CLP", "CNY",
    "COP", "CRC", "CUP", "CVE", "CZK", "DJF", "DKK", "DOP", "DZD", "EGP",
    "ERN", "ETB", "EUR", "FJD", "FKP", "GBP", "GEL", "GHS", "GIP", "GMD",
    "GNF", "GTQ", "GYD", "HKD", "HNL", "HRK", "HTG", "HUF", "IDR", "ILS",
    "INR", "IQD", "IRR", "ISK", "JMD", "JOD", "JPY", "KES", "KGS", "KHR",
    "KMF", "KPW", "KRW", "KWD", "KYD", "KZT", "LAK", "LBP", "LKR", "LRD",
    "LSL", "LYD", "MAD", "MDL", "MGA", "MKD", "MMK", "MNT", "MOP", "MRU",
    "MUR", "MVR", "MWK", "MXN", "MYR", "MZN", "NAD", "NGN", "NIO", "NOK",
    "NPR", "NZD", "OMR", "PAB", "PEN", "PGK", "PHP", "PKR", "PLN", "PYG",
    "QAR", "RON", "RSD", "RUB", "RWF", "SAR", "SBD", "SCR", "SDG", "SEK",
    "SGD", "SHP", "SLE", "SOS", "SRD", "SSP", "STN", "SVC", "SYP", "SZL",
    "THB", "TJS", "TMT", "TND", "TOP", "TRY", "TTD", "TWD", "TZS", "UAH",
    "UGX", "USD", "UYU", "UZS", "VED", "VES", "VND", "VUV", "WST", "XAF",
    "XCD", "XOF", "XPF", "YER", "ZAR", "ZMW", "ZWL",
    # Withdrawn euro-predecessor codes of member states that adopted the euro
    # during the TED electronic-data era (2007+). These are valid ISO-4217
    # codes that legitimately appear on historical notices (a Lithuanian
    # award published in 2013 was denominated in LTL) and are FX-convertible
    # via the fixed euro conversion rate, so their values already flow into
    # EUR aggregates. Same rationale as HRK (Croatia, withdrawn 2023) above.
    "SIT", "CYP", "MTL", "SKK", "EEK", "LVL", "LTL",
]
_ISO_LIST_CYPHER = "[" + ", ".join(f"'{c}'" for c in _ISO_4217) + "]"

# Company-to-company edges written by src/etl/load_ftm.py (Zucman thread):
# register ownership, control, board seats and representation, only ever
# between two legal entities.
_FTM_EDGES = "OWNS|CONTROLS|DIRECTOR_OF|REPRESENTATIVE_OF|DIRECTS"

# Expected max age (hours) between successful runs, per ETL cronjob.
# Tunable — these are the cadences a healthy staging/prod should hold.
SOURCE_CADENCE_HOURS: dict[str, int] = {
    "etl-gleif": 240,                 # weekly full dump + slack
    "etl-gleif-relationships": 336,
    "etl-ted-contracts": 48,          # near-daily procurement feed
    "etl-cellar-mirror": 48,          # daily EUR-Lex delta (gitops#290)
    "etl-eu-lobbying": 168,
    "etl-us-financials": 168,
    "etl-eu-listings": 168,
    "etl-firds": 168,
    "etl-openfigi": 168,
    "etl-us-companies": 720,
    "etl-eu-knowledge-graph": 720,
    "etl-eu-sanctions": 72,           # daily; five closed days went unseen at 168
    "etl-cdp": 2160,
    "etl-nuts": 8760,                 # NUTS revisions are ~3-yearly
    # Daily; a run also fails once the newest Eurostat month it holds is
    # over 100 days old, so this covers stale data as well as a broken job.
    "etl-eu-trade": 72,
    # Monthly (on the 3rd); a month and a week of slack. UCDP releases
    # yearly and COW v6 is fixed, so a successful run is the signal that
    # the source still answers with what was pinned.
    "etl-ucdp-conflicts": 840,
    "etl-cow-territorial-changes": 840,
    # Every three hours; a run with nothing new still succeeds. The weekly job
    # looks for the law recent procedures have produced since.
    "etl-eu-parliament": 24,
    "etl-eu-parliament-procedures": 192,
    # Monthly (on the 3rd) Scoreboard fetch; a run whose table is unchanged
    # still succeeds, so this watches the job, the counts above the data.
    "etl-rrf-recipients": 840,
    # Daily, after the CELLAR mirror and the legal-act spine.
    "etl-sanctions-regimes": 48,
    # Weekly (Mondays) into the stats store; a day of slack. The sources
    # publish yearly, so a successful run says the source still answers;
    # stats.public_finance_current says whether what it holds is recent.
    "etl-oecd-tax-revenue": 192,
    "etl-tax-observatory": 192,
    # The stats store's own sync (deployment-stats): daily at 03:00 with a
    # few hours' slack, and the Sunday reconcile with a day's.
    # Monthly (the 9th) FollowTheMoney registers; a week of slack.
    "etl-ftm-datasets": 912,
    # Latvia's register, whole (src/etl/registers/lv.py, Zucman Z2):
    # monthly, OpenSanctions re-exports it about weekly.
    "etl-register-lv": 912,
    # Every ten minutes: the event log's new entities (src/triggers). A full
    # run of one trigger can hold the next for a few hours.
    "etl-triggers": 12,
    "etl-source-catalogue": 30,
    "etl-esef-facts": 192,            # weekly, the day after the fetcher
    "etl-amf-notices": 30,            # daily
    # Monthly (the 12th); a week of slack. A run with no new stock still
    # succeeds, so this watches the job; stats.inpi_accounts_recent the data.
    "etl-inpi-accounts": 912,
    "etl-ted-notices": 30,            # daily
    "etl-ted-company-profiles": 30,   # daily
    "etl-info-financiere": 30,        # daily
    # Weekly (Mondays) national contract registers: Portugal's BASE and
    # France's DECP; a day of slack.
    "etl-base-pt": 192,
    "etl-decp-fr": 192,
    # Monthly (the 2nd) ISO 10383 venues; a week of slack.
    "etl-venues": 840,
    # Monthly (the 3rd): venues' OpenFIGI codes and Yahoo suffixes.
    "etl-map-venues": 840,
    # Weekly (Mondays, after etl-openfigi): links to other issuers' listings.
    "etl-unlink-foreign-listings": 192,
    "fontem-stats-sync-daily": 30,
    "fontem-stats-sync-weekly": 192,
}

# The countries' alpha-3 code on :Country and their NUTS-0 code in the
# stats store (src/stats_etl/countries.py), for the member states.
_MEMBER_NUTS0 = (
    ("AUT", "AT"), ("BEL", "BE"), ("BGR", "BG"), ("CYP", "CY"), ("CZE", "CZ"),
    ("DEU", "DE"), ("DNK", "DK"), ("EST", "EE"), ("GRC", "EL"), ("ESP", "ES"),
    ("FIN", "FI"), ("FRA", "FR"), ("HRV", "HR"), ("HUN", "HU"), ("IRL", "IE"),
    ("ITA", "IT"), ("LTU", "LT"), ("LUX", "LU"), ("LVA", "LV"), ("MLT", "MT"),
    ("NLD", "NL"), ("POL", "PL"), ("PRT", "PT"), ("ROU", "RO"), ("SWE", "SE"),
    ("SVN", "SI"), ("SVK", "SK"),
)
_MEMBER_NUTS0_CYPHER = "[" + ", ".join(
    f"['{a3}', '{n0}']" for a3, n0 in _MEMBER_NUTS0) + "]"

# Public-finance datasets and the most years their newest value may lag
# today: the usual publication delay plus a year, so the warning means a
# release was missed, not that one is due. Eurostat's annual government
# and national accounts reach year Y-1 in the autumn; the OECD edition
# each December reaches Y-2; the Tax Observatory releases irregularly
# (effective tax rates end in 2021 in the November 2024 version).
PUBLIC_FINANCE_MAX_LAG_YEARS: dict[str, int] = {
    "gov_10a_main": 2, "gov_10a_exp": 2, "gov_10a_taxag": 2,
    "nama_10_gdp": 2, "nasa_10_f_bs": 2, "nama_10_nfa_bs": 2,
    "prc_hicp_aind": 2,
    "oecd_tax_revenue": 3,
    "taxobs_offshore_wealth": 4, "taxobs_profit_shifting": 4,
    "taxobs_effective_tax": 6,
}


def _public_finance_current_query() -> str:
    rows = ", ".join(f"('{code}', {lag})"
                     for code, lag in PUBLIC_FINANCE_MAX_LAG_YEARS.items())
    return f"""
    WITH expected(code, max_lag) AS (VALUES {rows})
    SELECT count(*) AS violations,
           coalesce(string_agg(
               e.code || ' (' ||
               coalesce(extract(year FROM s.time_max)::int::text, 'empty') ||
               ')', ', ' ORDER BY e.code), '') AS detail
    FROM expected e
    LEFT JOIN fontem_stats.dataset_stats s ON s.dataset_code = e.code
    WHERE s.time_max IS NULL
       OR extract(year FROM s.time_max) < extract(year FROM now()) - e.max_lag
    """


def _cadence_freshness_query() -> str:
    rows = ",\n        ".join(
        f"('{job}', {hrs})" for job, hrs in SOURCE_CADENCE_HOURS.items()
    )
    return f"""
    WITH cadence(cronjob, max_hours) AS (VALUES
        {rows}
    ),
    last AS (
        SELECT cronjob_name,
               max(started_at) FILTER (WHERE status = 'success') AS last_ok
        FROM events.etl_run
        GROUP BY cronjob_name
    )
    SELECT count(*) AS violations,
           coalesce(string_agg(
               c.cronjob || ' (' ||
               coalesce(round(extract(epoch FROM (now() - l.last_ok)) / 3600)::text,
                        'never') || 'h/' || c.max_hours || 'h)',
               ', ' ORDER BY c.cronjob), '') AS detail
    FROM cadence c
    LEFT JOIN last l ON l.cronjob_name = c.cronjob
    WHERE l.last_ok IS NULL
       OR l.last_ok < now() - (c.max_hours || ' hours')::interval
    """


# --------------------------------------------------------------------------
# The catalog.
# --------------------------------------------------------------------------
#: The nodes named from Virtuoso's mirrors: id part, what one is called, label.
_MIRRORED = (("act", "legal act", "LegalAct"), ("item", "Wikidata item", "WikidataItem"))
#: mirror_names.REFRESH_DAYS and a month for the runs to get round to it.
MIRRORED_NAMES_MAX_DAYS = 150

ASSERTIONS: list[Assertion] = [
    # ---- Family A: primary keys (BLOCK) -----------------------------------
    Assertion(
        "keys.company_gmr_id_present", KEYS,
        "Every Company has a gmr_id", BLOCK, "cypher",
        # The label count comes from the count store and the present count
        # from company_gmr_id: 6 s on prod instead of a 90 s timeout.
        "CALL () { MATCH (c:Company) RETURN count(c) AS total } "
        "CALL () { MATCH (c:Company) WHERE c.gmr_id IS NOT NULL RETURN count(c) AS have } "
        "RETURN total, total - have AS violations",
        zero_violations("companies missing gmr_id", "total"),
        "gmr_id is the canonical join key; a null one orphans the node.",
    ),
    # Country codes are alpha-3 throughout the graph. Two loaders wrote
    # alpha-2 until 2026-09-01 (fixed at source), leaving 14,888 Company
    # rows to backfill. A code in the wrong form is not cosmetic: it
    # silently misses every country join — the NUTS entity linker, the
    # location-service lookups, the per-country sitemap shards.
    Assertion(
        "values.company_country_is_alpha3", VALUES,
        "Company.country is alpha-3", WARN, "cypher",
        "MATCH (c:Company) WHERE c.country IS NOT NULL "
        "RETURN count(*) AS total, "
        "count(CASE WHEN size(c.country) <> 3 THEN 1 END) AS violations",
        zero_violations("companies with a non-alpha-3 country", "total"),
        "Alpha-2 misses every country join silently. WARN not BLOCK while "
        "the backfill drains; raise it once it reaches zero.",
    ),
    Assertion(
        "values.authority_country_is_alpha3", VALUES,
        "Authority.country is alpha-3", BLOCK, "cypher",
        "MATCH (a:Authority) WHERE a.country IS NOT NULL "
        "RETURN count(*) AS total, "
        "count(CASE WHEN size(a.country) <> 3 THEN 1 END) AS violations",
        zero_violations("authorities with a non-alpha-3 country", "total"),
        "Authority has always been clean, so any drift here is a new "
        "loader regression rather than a backlog — hence BLOCK.",
    ),
    # ---- Family: grain integrity (BLOCK) — the Contract/Notice model ------
    # A :Contract must be the entity (one per real contract), never a raw TED
    # notice. If a modification notice ever carries the :Contract label again,
    # value aggregates silently double-count restatements — the exact bug the
    # Contract/Notice model exists to make structurally impossible.
    Assertion(
        "grain.no_contract_is_a_modification", GRAIN,
        "No :Contract node is a modification notice", BLOCK, "cypher",
        # Count store + contract_notice_type seek: 0.0 s instead of 44 s.
        "CALL () { MATCH (c:Contract) RETURN count(c) AS total } "
        "CALL () { MATCH (c:Contract) WHERE c.notice_type = 'can-modif' "
        "RETURN count(c) AS violations } RETURN total, violations",
        zero_violations("modification notices mislabelled :Contract", "total"),
        "A :Contract must be a real contract entity, not a can-modif notice. "
        "Non-zero => the projection regressed and totals double-count.",
    ),
    Assertion(
        "grain.contract_has_key", GRAIN,
        "Every :Contract has a contract_key", BLOCK, "cypher",
        # Count store + the contract_key constraint's index: 3 s, not 35 s.
        "CALL () { MATCH (c:Contract) RETURN count(c) AS total } "
        "CALL () { MATCH (c:Contract) WHERE c.contract_key IS NOT NULL "
        "RETURN count(c) AS have } RETURN total, total - have AS violations",
        zero_violations("contracts missing contract_key", "total"),
        "contract_key is the entity identity the notices group under; a null "
        "one means an unprojected notice leaked into the :Contract label.",
    ),
    Assertion(
        "grain.contract_has_notices", GRAIN,
        "Every TED :Contract has at least one :Notice", BLOCK, "cypher",
        "MATCH (c:Contract) RETURN count(*) AS total, "
        "count(CASE WHEN c.source IS NULL AND NOT (c)<-[:NOTICE_OF]-() "
        "THEN 1 END) AS violations",
        zero_violations("TED contracts with no notices", "total"),
        "A TED :Contract is projected from its notices, so it always has at "
        "least one. A contract with none means the projection half-ran, or a raw "
        "notice was mislabelled :Contract — either way totals are wrong. A "
        "register's contract (``source`` set, e.g. Portugal's BASE) is the "
        "register's own record and has no notices.",
    ),
    Assertion(
        "grain.register_contract_is_current", GRAIN,
        "Every register :Contract is counted (is_current)", BLOCK, "cypher",
        "MATCH (c:Contract) WHERE c.source IS NOT NULL "
        "RETURN count(*) AS total, "
        "count(CASE WHEN c.is_current IS NULL THEN 1 END) AS violations",
        zero_violations("register contracts without is_current", "total"),
        "A register's contract is one entity with no modification chain, so "
        "the sink stamps it is_current on every write. Every aggregate reads "
        "is_current: a register contract without it is in the lists but in no "
        "total. Until neo4j-sink#320 the sink dropped the stamp, and no "
        "Portuguese BASE contract was counted.",
    ),
    # ---- Triggers (src/triggers) and INPI's register, the first of them ------
    Assertion(
        "pipeline.trigger_tasks_given_up", PIPELINE,
        "No trigger task has failed until it was given up", WARN, "sql",
        _trigger_guarded("violations", "SELECT count(*) AS c FROM events.trigger_task "
                                       "WHERE state = 'failed'"),
        zero_violations("trigger tasks given up"),
        "A task is tried six times over about ten hours. One given up is an entity the "
        "trigger's source has and the graph does not: events.trigger_task.last_error says why.",
    ),
    Assertion(
        "pipeline.trigger_tasks_waiting", PIPELINE,
        "No entity has waited on a trigger for two days", WARN, "sql",
        _trigger_guarded("violations", "SELECT count(*) AS c FROM events.trigger_task "
                                       "WHERE state = 'waiting' AND done_at IS NULL "
                                       "AND queued_at < now() - interval '2 days'"),
        zero_violations("tasks waiting for over two days"),
        "etl-triggers runs every few minutes and takes new entities first. A queue that "
        "stands still means its runs end before their work does.",
    ),
    Assertion(
        "pipeline.inpi_companies_found", PIPELINE,
        "INPI's register knows most companies looked up (at most 15% absent)", WARN, "sql",
        _trigger_guarded("permille", "SELECT coalesce(1000 * count(*) FILTER "
                                     "(WHERE outcome = 'absent') / nullif(count(*), 0), 0) AS c "
                                     "FROM events.trigger_task "
                                     "WHERE trigger = 'inpi-rne' AND state = 'done'"),
        le_threshold("permille", 150, "per thousand absent"),
        "6.5% of the graph's French companies were not in the stock of March 2026 (public "
        "bodies, associations, companies founded since). Many more means the stock file is "
        "cut short, or too old for what enters the graph.",
    ),
    Assertion(
        "values.inpi_no_birth_month", VALUES,
        "No person from INPI's register carries a birth date", BLOCK, "cypher",
        "MATCH (p:Person) WHERE p.source_dataset = 'inpi-rne' AND p.birth_date IS NOT NULL "
        "RETURN count(p) AS violations",
        zero_violations("people with a birth date"),
        "The register gives officers' month of birth. It is used to tell two people of one "
        "name apart and is neither stored nor shown (the owner, 2026-12-10).",
    ),
    # ---- What reading INPI's first load by eye turned up (2026-12-13) --------
    # Each of these was found by hand that night. They look at every source.
    Assertion(
        "values.inpi_stake_has_no_percentage", VALUES,
        "No stake from INPI's register carries a percentage", BLOCK, "cypher",
        "MATCH ()-[r:OWNS]->() WHERE r.source_dataset = 'inpi-rne' "
        "AND r.pct_capital IS NOT NULL RETURN count(r) AS violations",
        zero_violations("stakes with a percentage"),
        "The register names partners, never shares. A flag on officers' companies, read as "
        "'sole shareholder', had put 100% on 7,765 stakes; it says that the officer company "
        "has a single shareholder itself (it is set on auditors), and GLEIF's parents agreed "
        "no more often with it than without.",
    ),
    Assertion(
        "grain.one_owner_of_the_whole", GRAIN,
        "No company has two holders who each own all of it", BLOCK, "cypher",
        "MATCH (o)-[r:OWNS]->(c:Company) "
        "WHERE r.pct_capital >= 99.9 AND coalesce(r.current, r.valid_to IS NULL) "
        "WITH c, r.source_dataset AS ds, count(DISTINCT o) AS n WHERE n > 1 "
        "RETURN count(*) AS violations, collect(c.name)[0] AS detail",
        zero_with_detail("companies owned whole by two holders at once"),
        "It cannot be. 883 companies had two or more 'sole' shareholders before the flag "
        "above was understood: the contradiction gives a misread field away.",
    ),
    Assertion(
        "grain.one_majority_owner", GRAIN,
        "A company has one majority holder at a time, per source", WARN, "cypher",
        "MATCH (o)-[r:OWNS]->(c:Company) "
        "WHERE r.pct_capital > 50 AND coalesce(r.current, r.valid_to IS NULL) "
        "WITH c, r.source_dataset AS ds, count(DISTINCT o) AS n WHERE n > 1 "
        "RETURN count(*) AS violations, collect(c.name)[0] AS detail",
        zero_with_detail("companies with two current majority holders"),
        "163 on 2026-12-13, all AMF's: a holder that sells declares nothing more, so its last "
        "stake stood beside the buyer's (Tivoly: Holding Tivoly, 2014, and Peugeot Frères "
        "Industrie, 2022). Its loader now ends a stake a later one leaves no room for. The 65 "
        "left are for a reader: two notices about one sale, or a person and their own holding.",
    ),
    Assertion(
        "values.nobody_runs_a_struck_off_company", VALUES,
        "Nobody is in office at a company INPI has struck off", BLOCK, "cypher",
        "MATCH ()-[r:DIRECTS|DIRECTOR_OF|OWNS]->(c:Company) "
        "WHERE r.source_dataset = 'inpi-rne' AND r.current AND c.struck_off_date IS NOT NULL "
        "RETURN count(r) AS violations",
        zero_violations("people or companies in office at a dissolved company"),
        "The register leaves officers marked active after the strike-off: 10,741 were loaded "
        "so. The strike-off date itself was right for 199 of 200 checked with INSEE.",
    ),
    Assertion(
        "values.company_creation_date_is_a_date", VALUES,
        "Company creation dates are dates, not filler (sample of 1 in 32)", WARN, "cypher",
        "MATCH (c:Company) WHERE c.gmr_id < '08' AND c.entity_creation_date IS NOT NULL "
        "RETURN count(c) AS total, "
        "count(CASE WHEN left(c.entity_creation_date, 10) IN ['1900-01-01', '1901-01-01'] "
        "OR c.entity_creation_date < '0700' THEN 1 END) AS violations",
        zero_violations("filler creation dates", "total"),
        "1 January 1900, or a year cut short (0021-03-14). About 4 in 1,000, from GLEIF, "
        "whose loader no longer passes them on; what is there goes as companies are sent again.",
    ),
    Assertion(
        "values.company_ended_after_it_began", VALUES,
        "No company was struck off before it was created (sample of 1 in 32)", WARN, "cypher",
        "MATCH (c:Company) WHERE c.gmr_id < '08' AND c.struck_off_date IS NOT NULL "
        "AND c.entity_creation_date IS NOT NULL RETURN count(c) AS total, "
        "count(CASE WHEN c.struck_off_date < left(c.entity_creation_date, 10) THEN 1 END) "
        "AS violations",
        zero_violations("companies that ended before they began", "total"),
        "The creation date was first read from the day a company joined its present court's "
        "register, which starts anew when its seat moves. One in five was a year or more off.",
    ),
    Assertion(
        "values.person_is_a_person", VALUES,
        "People from registers are not organisations", WARN, "cypher",
        "MATCH (p:Person) WHERE toUpper(p.name) =~ '(^|.* )(HOLDING|FEDERATION|COMITE|"
        "REPRESENTANT|SYNDICAT|ASSOCIATION|MUTUELLE|SOCIETE|LIMITED|LTD|GMBH|CONSULTANTS|"
        "CHAMBRE|MAIRIE|SARL)( .*|$)' OR p.name =~ '.*[0-9:].*' "
        "RETURN count(p) AS violations, collect(p.name)[0] AS detail",
        zero_with_detail("people named like an organisation or a note"),
        "Clerks enter organisations in the person form: 'Vigot Holding', 'Comité "
        "interprofessionnel du vin de Champagne', 'Représentant la ville de Créteil: ...'.",
    ),
    Assertion(
        "grain.nobody_runs_150_companies", GRAIN,
        "No person is in office at 150 companies or more", WARN, "cypher",
        "MATCH (p:Person) WITH p, COUNT { (p)-[r:DIRECTS WHERE coalesce(r.current, true)]->() } "
        "AS n WHERE n >= 150 RETURN count(p) AS violations, collect(p.name)[0] AS detail",
        zero_with_detail("people in office at 150 companies or more"),
        "The sign of several people made one. The most on 2026-12-13 was 70 in Latvia and 64 "
        "in France (a financier of leased aircraft), each looked at and real.",
    ),
    Assertion(
        "values.other_procedure_flags_nothing", VALUES,
        "An 'other' procedure is not called 'No call for bids' (1 in 16 recent contracts)",
        BLOCK, "cypher",
        "MATCH (c:Contract) WHERE c.contract_key STARTS WITH 'a' "
        "AND c.procedure_type IN ['oth-single', 'oth-mult', 'unpublished'] "
        "AND (c.is_no_call IS NOT NULL OR c.is_non_open IS NOT NULL) "
        "RETURN count(c) AS violations",
        zero_violations("flags on a procedure that says nothing"),
        "eForms' 'other single-stage procedure' does not say whether there was a call, and "
        "the page said in red that there was none; of 102 such awards whose procedure "
        "France's register states, 85 had one. event-schemas 0.37.1 leaves the flags unknown. "
        "Non-zero: a store built with an older one, or a path around contract_red_flags.",
    ),
    # ---- One company is one company (src/data_quality/company_identity.py) ---
    Assertion(
        "consistency.same_as_class_is_one_company", CONSISTENCY,
        "SAME_AS classes hold one company: official numbers agree (at most 1 in 1,000 not)",
        BLOCK, "consistency", "SameAsClasses",
        at_most_share(0.001, "SAME_AS classes holding two companies"),
        "Every page reads a class as one company. On 2026-12-14 836 of the 24,652 classes that "
        "could be checked held two. The links are made pair by pair, and the two ends "
        "rarely have a number each: A is like B, B like C, and nobody compares A with C. "
        "The consolidator must not join two classes whose numbers contradict each other: since "
        "that day it doesn't, and its split_classes took those apart (0 left). If this fails, "
        "run split_classes --dry-run and look at which rule made the links.",
    ),
    Assertion(
        "consistency.company_node_is_one_company", CONSISTENCY,
        "A company's VAT number and its LEI are the same company's (at most 1 in 1,000 not)",
        BLOCK, "consistency", "CompanyNodes",
        at_most_share(0.001, "records holding two companies"),
        "Amarante, the security firm that trains EU staff, and a dissolved Amarante near Lille "
        "shared a record (found 2026-12-13 because someone was in office at a company struck "
        "off). TED suppliers were attached by name to a company already there, and their VAT "
        "number written on it: 449 of 7,165 on 2026-12-14, 1 in 16, repaired that day (0 left). "
        "A loader attaches by official number only; a link by name is a SAME_AS, which can be "
        "taken back. If this fails, a loader writes a VAT number on a record it found by name.",
    ),
    Assertion(
        "golden.boards_everyone_knows", GOLDEN,
        "Well-known chairs are on their companies' boards (4 of 5)", BLOCK, "cypher",
        "UNWIND [['775670417', 'ARNAULT'], ['582110987', 'ARNAULT'], ['542107651', 'CLAMADIEU'], "
        "['552032534', 'SCHNEPP'], ['552081317', 'FONTANA']] AS x "
        "MATCH (n:Company) WHERE n.registered_as = x[0] AND n.country = 'FRA' "
        "WITH x, collect(n) AS ns UNWIND ns AS n "
        "OPTIONAL MATCH (n)-[:SAME_AS*1..3]-(t:Company) "
        "WITH x, ns, collect(DISTINCT t) AS joined WITH x, ns + joined AS cls "
        "WITH x, any(c IN cls WHERE EXISTS { (c)<-[r:DIRECTS WHERE r.current]-(p:Person) "
        "WHERE toUpper(p.name) ENDS WITH x[1] }) AS found "
        "RETURN count(DISTINCT CASE WHEN found THEN x END) AS found",
        at_least("found", 4, "chairs found"),
        "LVMH and Christian Dior (Arnault), Engie (Clamadieu), Danone (Schnepp), EDF (Fontana). "
        "The dry run lost LVMH's chairman, whom INPI files under 'Autre'; no count showed it. "
        "People leave: when two are gone, look them up and change the list.",
    ),
    Assertion(
        "coverage.register_twins_joined", COVERAGE,
        "Records of one French company number are joined (at most 3% not)", WARN, "cypher",
        "MATCH (c:Company) WHERE c.country = 'FRA' AND c.registered_as IS NOT NULL "
        "WITH c.registered_as AS number, count(c) AS n, "
        "sum(CASE WHEN EXISTS { (c)-[:SAME_AS]-() } THEN 0 ELSE 1 END) AS alone WHERE n > 1 "
        "RETURN 1000 * sum(CASE WHEN alone > 0 THEN 1 ELSE 0 END) / count(*) AS permille",
        le_threshold("permille", 30, "per thousand not joined"),
        "Officers hang on one record and a page reads them over SAME_AS; from a record not "
        "joined yet, a company seems to have none. 54 per thousand on 2026-12-13, waiting "
        "for a consolidator days behind.",
    ),
    Assertion(
        "coverage.contracts_after_strike_off", COVERAGE,
        "Few French contracts are signed half a year after the supplier was struck off (<= 1%)",
        WARN, "cypher",
        "MATCH (k:Contract)-[:AWARDED_TO]->(c:Company) "
        "WHERE k.contract_key STARTS WITH 'decp-fr:2000' "
        "RETURN 1000 * count(CASE WHEN date(k.signed_date) > date(c.struck_off_date) "
        "+ duration({days: 180}) THEN 1 END) / count(k) AS permille",
        le_threshold("permille", 10, "per thousand"),
        "3 per thousand on 2026-12-13: buyers still giving a dissolved company's number after "
        "a merger (Socotec France, 2018). More would mean a strike-off date read wrongly.",
    ),
    # ---- France's DECP (load_decp_fr) ----------------------------------------
    Assertion(
        "grain.decp_amounts_believable", GRAIN,
        "No French register contract counts a billion or more", BLOCK, "cypher",
        "MATCH (c:Contract) WHERE c.contract_key STARTS WITH 'decp-fr:' "
        "RETURN count(c) AS total, "
        "count(CASE WHEN c.value_eur > 1e9 "
        "AND NOT coalesce(c.value_low_confidence, false) THEN 1 END) AS violations",
        zero_violations("DECP contracts counted above a billion", "total"),
        "DECP's amounts are typed in by 29,000 buyers: as published they sum to four "
        "trillion a year, most of it 99,999,999,999 and the like. The loader withholds "
        "placeholders and what the source calls aberrant, and marks anything above a "
        "billion low-confidence, so no total reads it. Non-zero: a path around those rules.",
    ),
    Assertion(
        "coverage.decp_contracts_name_a_supplier", COVERAGE,
        "French register contracts name their supplier, or print that they don't", WARN, "cypher",
        # By key, and no property read where there is a supplier: 70 s otherwise.
        "MATCH (c:Contract) WHERE c.contract_key STARTS WITH 'decp-fr:' "
        "RETURN count(c) AS total, count(CASE WHEN EXISTS { (c)-[:AWARDED_TO]->() } THEN 1 "
        "WHEN c.suppliers_withheld_count > 0 THEN 1 END) AS covered",
        min_coverage(0.95, "DECP contracts with a supplier"),
        "96% did on 2026-12-13; the rest are blank at the source. A fall means a feed dropped "
        "the holders' ids or the loader stopped reading them, and the contracts drop off every "
        "company page. It looked at one twentieth of the register until then, and so never saw "
        "that EDF prints 'Donnée protégée' for the supplier of each of its 6,750 contracts.",
    ),
    Assertion(
        "coverage.decp_contracts_recent", COVERAGE,
        "The French register holds contracts published in the last month", WARN, "cypher",
        "MATCH (c:Contract) WHERE c.contract_key STARTS WITH 'decp-fr:2000' "
        "WITH max(c.publication_date) AS newest "
        "RETURN CASE WHEN newest IS NULL THEN null "
        "ELSE duration.inDays(date(newest), date()).days END AS days",
        in_band_once_loaded("days", 0, 45, "days since the newest contract"),
        "The consolidated file is republished daily. A weekly run that succeeds on a file "
        "whose feeds have stopped looks healthy by the job alone.",
    ),
    Assertion(
        "keys.company_gmr_id_unique", KEYS,
        "Company.gmr_id is unique", BLOCK, "cypher",
        "MATCH (c:Company) WHERE c.gmr_id IS NOT NULL "
        "WITH c.gmr_id AS k, count(*) AS n WHERE n > 1 RETURN count(*) AS violations",
        zero_violations("duplicate gmr_ids"),
        "Two nodes sharing a gmr_id means the UUID5 derivation collided or a merge missed.",
    ),
    Assertion(
        "keys.contract_id_present", KEYS,
        "Every Contract has a ted_notice_id, or is a register's", BLOCK, "cypher",
        # Count store + contract_ted_notice_id: 8 s instead of 44 s. A
        # register's contract (Portugal's BASE) has no notice: it is keyed
        # "<source>:<id>", counted by prefix on the contract_key index.
        "CALL () { MATCH (c:Contract) RETURN count(c) AS total } "
        "CALL () { MATCH (c:Contract) WHERE c.ted_notice_id IS NOT NULL "
        "RETURN count(c) AS have } "
        f"CALL () {{ UNWIND {REGISTER_KEY_PREFIXES} AS p MATCH (c:Contract) "
        "WHERE c.contract_key STARTS WITH p RETURN count(c) AS registered } "
        "RETURN total, total - have - registered AS violations",
        zero_violations("contracts missing ted_notice_id", "total"),
        "ted_notice_id is the merge key; a contract without one can never be updated and "
        "duplicates on re-ingest. A register's contract is keyed by its contract_key, "
        "which the store holds unique.",
    ),
    Assertion(
        "keys.contract_id_unique", KEYS,
        "Contract.ted_notice_id is unique", BLOCK, "cypher",
        "MATCH (c:Contract) WHERE c.ted_notice_id IS NOT NULL "
        "WITH c.ted_notice_id AS k, count(*) AS n WHERE n > 1 RETURN count(*) AS violations",
        zero_violations("duplicate ted_notice_ids"),
        "Two nodes sharing a ted_notice_id would double-count the award in every aggregate.",
    ),
    Assertion(
        "keys.disclosure_id_unique", KEYS,
        "Disclosure (disclosure_id, system) is unique", BLOCK, "cypher",
        "MATCH (d:Disclosure) WHERE d.disclosure_id IS NOT NULL "
        "WITH d.disclosure_id AS id, d.system AS s, count(*) AS n "
        "WHERE n > 1 RETURN count(*) AS violations",
        zero_violations("duplicate disclosure composite keys"),
        "The (disclosure_id, system) pair is the idempotency key for every disclosure loader.",
    ),
    Assertion(
        "keys.authority_id_present", KEYS,
        "Every Authority has an authority_id", BLOCK, "cypher",
        "MATCH (a:Authority) "
        "RETURN count(*) AS total, count(*) - count(a.authority_id) AS violations",
        zero_violations("authorities missing authority_id", "total"),
        "authority_id is the merge key; an authority without one strands its AWARDED edges on "
        "re-ingest.",
    ),
    Assertion(
        "keys.financialyear_unique", KEYS,
        "FinancialYear (gmr_id, year, source) is unique", BLOCK, "cypher",
        "MATCH (f:FinancialYear) WITH f.gmr_id AS g, f.year AS y, f.source AS s, "
        "count(*) AS n WHERE n > 1 RETURN count(*) AS violations",
        zero_violations("duplicate financial-year keys"),
        "One row per (gmr_id, year, source); duplicates double financial aggregates silently.",
    ),
    Assertion(
        "keys.sanctioned_id_present", KEYS,
        "Every SanctionedEntity has an entity_id", BLOCK, "cypher",
        "MATCH (s:SanctionedEntity) "
        "RETURN count(*) AS total, count(*) - count(s.entity_id) AS violations",
        zero_violations("sanctioned entities missing entity_id", "total"),
        "entity_id is the merge key for sanctions re-ingests; without it re-runs duplicate "
        "entries.",
    ),
    Assertion(
        "keys.lobbyist_label_present", KEYS,
        "Every eu-lobbying Disclosure carries the :Lobbyist label", BLOCK, "cypher",
        "MATCH (d:Disclosure {system:'eu-lobbying'}) "
        "RETURN count(*) AS total, "
        "count(*) - count(CASE WHEN 'Lobbyist' IN labels(d) THEN 1 END) AS violations",
        zero_violations("lobbying disclosures missing :Lobbyist", "total"),
        "Regression guard for the sink label-promotion fix (backlog #23).",
    ),

    # ---- Contract-modification meters (P0 of the single-path plan) ------
    # RED on purpose today. They measure the damage described in gitops
    # docs/roadmap/contract-modifications-single-path.md and must burn down
    # to zero as P1-P6 land; the last one is the definition of done for P6.
    # WARN, not BLOCK, because they report a known state, not a regression;
    # promote to BLOCK once P6 has run. Baselines measured on prod 2026-09-12.
    Assertion(
        "grain.eforms_entity_without_procedure_id", GRAIN,
        "eForms-era contract entities carry procedure_id", WARN, "cypher",
        "MATCH (c:Contract) WHERE c.publication_date >= '2024-01-01' "
        "AND c.contract_key =~ '[0-9a-f-]{36}' AND c.procedure_id IS NULL "
        "RETURN count(*) AS violations",
        zero_violations("eForms entities without procedure_id"),
        "Identity derives from procedure_id first. An eForms-era entity "
        "without one was stamped by the transport that delivered it (the "
        "monthly archive path), not from the notice, and is keyed by its "
        "notice UUID, a key no later modification can match. Baseline 751,437.",
    ),
    Assertion(
        "grain.notice_held_under_one_number", GRAIN,
        "No notice is held with and without its number's leading zeros", BLOCK, "cypher",
        "MATCH (n:Notice) WHERE n.ted_notice_id =~ '[1-9][0-9]{0,4}-[0-9]{4}' "
        "AND EXISTS { MATCH (:Notice {ted_notice_id: right('000000' + n.ted_notice_id, 11)}) } "
        "RETURN count(n) AS violations",
        zero_violations("notices held a second time without their leading zeros"),
        "TED's search API writes 92074-2023 where the notice prints 092074-2023. Two "
        "loaders each took one form, and 18,560 modifications were held twice, 2,618 of "
        "them as contracts of their own (fontem-api#812). `src.etl.retire_unpadded_twins` "
        "retires the copies.",
    ),
    Assertion(
        "grain.split_modifications", GRAIN,
        "Modification notices resolve to their award's entity", WARN, "cypher",
        "MATCH (m:Notice) WHERE m.notice_type = 'can-modif' "
        "AND m.modifies_publication_number IS NOT NULL "
        "AND coalesce(m.back_link_status, '') <> 'rejected' "
        "WITH m, CASE WHEN m.modifies_publication_number =~ '[0-9a-f-]{36}-[0-9]+' "
        "THEN left(m.modifies_publication_number, 36) END AS ref_uuid, "
        "CASE WHEN m.modifies_publication_number =~ '[0-9]+-[0-9]{4}' "
        "THEN ltrim(m.modifies_publication_number, '0') END AS ref_pub "
        "OPTIONAL MATCH (a1:Notice {ted_notice_id: ref_uuid}) "
        "OPTIONAL MATCH (a2:Notice) WHERE a2.ted_publication_number IN "
        "[ref_pub, CASE WHEN size(ref_pub) < 11 THEN right('000000' + ref_pub, 11) END] "
        "WITH m, coalesce(a1, a2) AS a "
        "RETURN count(DISTINCT m) AS total, "
        "sum(CASE WHEN a IS NOT NULL AND a.contract_key <> m.contract_key "
        "THEN 1 ELSE 0 END) AS violations",
        zero_violations("modifications whose award sits under another key"),
        "A back-link is a TED publication number or the award's versioned "
        "notice UUID; both are seekable since the 2026-09-12 indexes. A number is "
        "looked up with and without leading zeros: read literally, this check passed "
        "over 5,477 modifications kept apart from their award (2026-12-14). A "
        "resolvable back-link whose award carries a different contract_key "
        "is one real contract counted twice. Baseline 11,349. A back-link "
        "the sink REJECTED (a buyer's typo naming another country's "
        "contract; fontem-neo4j-sink plausibility.py) is excluded: keeping "
        "those two apart is the correct outcome, and "
        "grain.rejected_back_link_still_joined watches them instead.",
    ),
    Assertion(
        "grain.rejected_back_link_still_joined", GRAIN,
        "A rejected back-link joins nothing", WARN, "cypher",
        "MATCH (m:Notice { back_link_status: 'rejected' }) "
        "WITH m, CASE WHEN m.modifies_publication_number =~ '[0-9]+-[0-9]{4}' "
        "THEN m.modifies_publication_number END AS ref_pub, "
        "coalesce(m.modifies_notice_id, CASE WHEN m.modifies_publication_number "
        "=~ '[0-9a-f-]{36}-[0-9]+' THEN left(m.modifies_publication_number, 36) END) "
        "AS ref_uuid "
        "OPTIONAL MATCH (a1:Notice {ted_notice_id: ref_uuid}) "
        "OPTIONAL MATCH (a2:Notice {ted_publication_number: ref_pub}) "
        "WITH m, coalesce(a1, a2) AS a "
        "RETURN count(*) AS total, "
        "sum(CASE WHEN a IS NOT NULL AND (EXISTS { (m)-[:MODIFIES]->(a) } OR "
        "EXISTS { (m)-[:NOTICE_OF]->(:Contract)<-[:NOTICE_OF]-(a) }) "
        "THEN 1 ELSE 0 END) AS violations",
        zero_violations("rejected back-links that still join two notices"),
        "81781-2024, a Bulgarian lift-maintenance contract, publishes that it "
        "modifies 037303-2022, a DB Netz rail notice; trusting it put 568 "
        "German notices on a Bulgarian university's contract (190 entities "
        "fused this way, rebuilt 2026-09-21 with `python -m "
        "neo4j_sink.repair_chains`). The sink now refuses a back-link when "
        "nothing carries over and the countries differ. A violation here "
        "means a refused pair shares an entity or a MODIFIES edge again: "
        "run repair_chains scan.",
    ),
    Assertion(
        "grain.doubtful_back_links", GRAIN,
        "Back-links with nothing in common stay rare", WARN, "cypher",
        "MATCH (m:Notice { back_link_status: 'doubtful' }) "
        "RETURN count(m) AS doubtful",
        le_threshold("doubtful", 2000, "doubtful back-links"),
        "Same country, but no procedure, buyer, contractor or title in "
        "common. Kept linked on purpose — most are real contracts our entity "
        "matching failed to recognise (Stuttgart 21 lots under a consortium's "
        "name) and splitting them would under-report value — but some are "
        "wrong numbers. Measured at 0.4 % of links (about 1,000 once every "
        "notice has been through the link step); the ceiling is twice that. "
        "Over it, either matching got worse or a producer started emitting "
        "bad back-links.",
    ),
    Assertion(
        "grain.modification_only_entities", GRAIN,
        "No eForms-era entity is built from modifications alone", WARN, "cypher",
        "MATCH (c:Contract) WHERE c.publication_date >= '2024-01-01' "
        "AND EXISTS { (:Notice)-[:NOTICE_OF]->(c) } "
        "AND NOT EXISTS { (n:Notice)-[:NOTICE_OF]->(c) WHERE n.notice_type <> 'can-modif' } "
        "RETURN count(*) AS violations",
        zero_violations("entities with no award notice behind them"),
        "Such an entity either duplicates an award held under another key or "
        "stands in for an award never ingested. After P6 the first class is "
        "merged and the second carries award_ingested=false and is excluded "
        "here. Baseline 29,144.",
    ),

    # ---- Family B: referential integrity (BLOCK) --------------------------
    Assertion(
        "refs.contract_has_authority", REFS,
        "Every Contract is AWARDED by an Authority", BLOCK, "cypher",
        "MATCH (c:Contract) WHERE NOT (c)<-[:AWARDED]-(:Authority) RETURN count(*) AS violations",
        zero_violations("contracts with no awarding authority"),
        "Every TED award names its contracting authority; a contract without one lost its buyer "
        "side in ingest.",
    ),
    Assertion(
        "refs.contract_has_company", REFS,
        "Every awarded Contract is AWARDED_TO a Company or InvestmentFund",
        BLOCK, "cypher",
        "MATCH (c:Contract) WHERE NOT (c)-[:AWARDED_TO]->(:Company) "
        "AND NOT (c)-[:AWARDED_TO]->(:InvestmentFund) "
        # Notices that published no awardee — named tenderers only, or no
        # resolvable/published winner — legitimately have no AWARDED_TO
        # edge. The loader keeps them (so their BID_ON tenderer provenance
        # survives) and marks them value_quality_flag='no_awarded_value';
        # they are excluded from every value aggregate. Treating them as a
        # referential violation blocked the gate on real, correct upstream
        # data, so exempt them. coalesce keeps a null-flag contract that is
        # genuinely missing its winner as a violation.
        "AND coalesce(c.value_quality_flag, '') <> 'no_awarded_value' "
        # The cleaning stage withholds a "winner" whose name is not a name
        # (notice text, a URL, "see the annex"): the contract keeps its value
        # and names no awardee, by design. All 726 prod violations on
        # 2026-09-29 were exactly that.
        "AND coalesce(c.suppliers_withheld_count, 0) = 0 "
        # France's register leaves it blank on some 3% of contracts:
        # coverage.decp_contracts_name_a_supplier watches that share.
        "AND coalesce(c.source, '') <> 'decp-fr' "
        "RETURN count(*) AS violations",
        zero_violations("awarded contracts not awarded to a company or fund"),
        "The awardee may be relabeled :InvestmentFund once GLEIF confirms "
        "its category is FUND (an :InvestmentFund can win a contract), so "
        "both labels are valid targets. Guarding only :Company made the "
        "gate fail the moment a fund awardee was relabeled (#270). "
        "no_awarded_value contracts (no published winner) are exempt: they "
        "carry no awardee by design and are out of every value aggregate. "
        "So are contracts whose every winner the cleaning stage withheld "
        "(suppliers_withheld_count > 0): the name was not a name.",
    ),
    Assertion(
        "refs.financialyear_has_company", REFS,
        "Every FinancialYear is REPORTED by a Company or InvestmentFund",
        BLOCK, "cypher",
        "MATCH (f:FinancialYear) WHERE NOT EXISTS { (:Company)-[:REPORTED]->(f) } "
        "AND NOT EXISTS { (:InvestmentFund)-[:REPORTED]->(f) } "
        "RETURN count(*) AS violations",
        zero_violations("financial years with no reporting entity"),
        "The reporter may be relabeled :InvestmentFund when GLEIF's "
        "category is FUND; both labels are valid (#270 alignment).",
    ),
    Assertion(
        "refs.subsidiary_no_selfloop", REFS,
        "SUBSIDIARY_OF has no self-loops", BLOCK, "cypher",
        "MATCH (a)-[:SUBSIDIARY_OF]->(a) RETURN count(*) AS violations",
        zero_violations("self-referential SUBSIDIARY_OF edges"),
        "GLEIF self-consolidation rows must never materialise as a company owning itself.",
    ),
    Assertion(
        "refs.sameas_no_selfloop", REFS,
        "SAME_AS has no self-loops", BLOCK, "cypher",
        "MATCH (a)-[:SAME_AS|SAME_AS_CANDIDATE]->(a) RETURN count(*) AS violations",
        zero_violations("self-referential SAME_AS edges"),
        "A SAME_AS self-loop is a dedup-rule bug; it would let the merge engine collapse a node "
        "into itself. Candidates are covered too: a self-loop is just as wrong as a proposal, "
        "and catching it there catches the rule bug before a reviewer is asked to rule on it.",
    ),
    # ---- Company-to-company register links (load_ftm, Zucman Z1) ---------
    # The graph keeps no natural persons (GDPR decision of 2026-05-01; the
    # only exception is EU-sanctioned people, as :SanctionedEntity). The FtM
    # loader drops every Person and every link touching one before it emits;
    # these hold it to that downstream.
    # People national registers name (owners, board members): loaded as
    # :Person since the owner's decision of 2026-11-25 (Zucman Z2).
    Assertion(
        "keys.person_has_register", KEYS,
        "Every person names the register it comes from", BLOCK, "cypher",
        "MATCH (p:Person) WHERE p._stub IS NULL OR NOT p._stub "
        "RETURN count(p) AS total, "
        "count(CASE WHEN p.source_dataset IS NULL "
        "OR (p.source_dataset = 'lv_business_register' AND p.ftm_id IS NULL) "
        "THEN 1 END) AS violations",
        zero_violations("people without a register record", "total"),
        "A person comes from a register or a regulator's notices and says which. "
        "Latvia's are keyed by the export's record id as well; AMF's and INPI's "
        "sources give people none. One without a source was minted by something "
        "else, which nothing is meant to do.",
    ),
    Assertion(
        "values.person_has_name", VALUES,
        "Every person has a name", BLOCK, "cypher",
        "MATCH (p:Person) WHERE (p._stub IS NULL OR NOT p._stub) "
        "AND (p.name IS NULL OR trim(p.name) = '') RETURN count(p) AS violations",
        zero_violations("people without a name"),
        "Search and every page show a person by name; the loader builds one from "
        "the first and last names when the register gives no full name.",
    ),
    Assertion(
        "refs.person_no_stub", REFS,
        "No person is a placeholder a link created", BLOCK, "cypher",
        "MATCH (p:Person) WHERE p._stub RETURN count(p) AS violations",
        zero_violations("placeholder people"),
        "The register loaders upsert every person before the links that name them, "
        "so a stub is a link to someone the loader never emitted.",
    ),
    Assertion(
        "refs.ftm_edges_between_legal_entities", REFS,
        "Register links run from a company or a person to a company", BLOCK, "cypher",
        f"MATCH (a)-[r:{_FTM_EDGES}]->(b) WHERE r.source_dataset IS NOT NULL "
        "RETURN count(r) AS total, count(CASE WHEN NOT ((a:Company OR a:InvestmentFund "
        "OR a:Person) AND (b:Company OR b:InvestmentFund)) THEN 1 END) AS violations",
        zero_violations("links with an unexpected endpoint", "total"),
        "OWNS / CONTROLS / DIRECTOR_OF / REPRESENTATIVE_OF / DIRECTS come from "
        "register statements about a company: its owner or director is a company "
        "or a person, and what they own or direct is a company. Anything else is "
        "a mis-keyed IRI.",
    ),
    Assertion(
        "refs.register_directs_person_to_company", REFS,
        "A register's DIRECTS link runs from a person", BLOCK, "cypher",
        "MATCH (a)-[r:DIRECTS]->() WHERE r.source_dataset IS NOT NULL "
        "RETURN count(r) AS total, count(CASE WHEN NOT a:Person THEN 1 END) AS violations",
        zero_violations("DIRECTS links whose director is not a person", "total"),
        "A company on another company's board is DIRECTOR_OF; DIRECTS is a person's "
        "seat. The legacy readers (contracts, person pages) rely on the split.",
    ),
    Assertion(
        "refs.ftm_edges_no_stub_endpoint", REFS,
        "Register links never point at a placeholder node", BLOCK, "cypher",
        f"MATCH (a)-[r:{_FTM_EDGES}]->(b) "
        "RETURN count(r) AS total, "
        "count(CASE WHEN a._stub OR b._stub THEN 1 END) AS violations",
        zero_violations("links ending at a {_stub} placeholder", "total"),
        "The loader upserts every company it links before the link, so an "
        "endpoint the sink had to stub is an orphan edge: a dropped person or a "
        "company the loader never emitted.",
    ),
    Assertion(
        "refs.ftm_edges_no_selfloop", REFS,
        "No company owns, controls or directs itself", BLOCK, "cypher",
        f"MATCH (a)-[r:{_FTM_EDGES}]->(a) RETURN count(r) AS violations",
        zero_violations("self-referential register links"),
        "Two register entries resolving to one node must not become a loop.",
    ),
    Assertion(
        "keys.ftm_edges_have_source", KEYS,
        "Every register link names its dataset", BLOCK, "cypher",
        f"MATCH ()-[r:{_FTM_EDGES}]->() "
        "RETURN count(r) AS total, "
        "count(CASE WHEN r.source_dataset IS NULL THEN 1 END) AS violations",
        zero_violations("links without source_dataset", "total"),
        "The provenance a reader is shown, and the key the per-dataset checks "
        "count by.",
    ),
    Assertion(
        "coverage.ftm_latvia_links_in_band", COVERAGE,
        "Latvian register: company-to-company links within the measured band", WARN, "cypher",
        "MATCH (a)-[r:OWNS|DIRECTOR_OF]->() "
        "WHERE r.source_dataset = 'lv_business_register' AND (a:Company OR a:InvestmentFund) "
        "RETURN count(r) AS links",
        in_band_once_loaded("links", 12000, 22000, "Latvian register links"),
        "OpenSanctions' lv_business_register (2026-11-14) gave 16,866 distinct "
        "company pairs (15,815 ownership, 1,051 board); the whole register "
        "(2026-11-24 profile) has 17,682 company-to-company links. People's links "
        "are not counted here. Far below: a silent drop; far above: duplicates.",
    ),
    Assertion(
        "coverage.lv_register_people_in_band", COVERAGE,
        "Latvian register: people within the measured band", WARN, "cypher",
        "MATCH (p:Person {source_dataset: 'lv_business_register'}) RETURN count(p) AS people",
        in_band_once_loaded("people", 300000, 460000, "Latvian register people"),
        "The first prod load (2026-12-05, export 20261128180736-lce) gave 379,250 people, "
        "as the register profile predicted (379k). Far below: a dropped kind of record; "
        "far above: one person minted twice.",
    ),

    # ---- Source catalogue (load_source_catalogue; owner, 2026-12-05) -------
    Assertion(
        "refs.catalogue_national_source_linked", REFS,
        "Every national source is in a category and covers a country", BLOCK, "cypher",
        "MATCH (s:DataSource {scope: 'national'}) "
        "RETURN count(s) AS total, count(CASE WHEN NOT (s)-[:IN_CATEGORY]->(:SourceCategory) "
        "OR NOT (s)-[:COVERS]->(:Country) THEN 1 END) AS violations",
        zero_violations("national sources without a category or a country", "total"),
        "The Catalogue page groups national sources by kind and country; one without "
        "either link is invisible there. The country must exist as a :Country node.",
    ),
    Assertion(
        "coverage.catalogue_sources_in_band", COVERAGE,
        "The source catalogue holds the sources it lists", WARN, "cypher",
        "MATCH (s:DataSource) RETURN count(s) AS sources",
        in_band_once_loaded("sources", 100, 400, "catalogue sources"),
        "src/catalogue/sources.yaml listed 121 sources when it was introduced (2026-12-05). "
        "Far below: the catalogue job emitted part of it; it only grows by hand.",
    ),
    Assertion(
        "coverage.catalogue_loaded_source_dated", COVERAGE,
        "A source a loader keeps fresh says when it last loaded", WARN, "cypher",
        "MATCH (s:DataSource {status: 'loaded'}) WHERE size(coalesce(s.cronjobs, [])) > 0 "
        "RETURN count(s) AS total, count(CASE WHEN s.last_loaded_at IS NULL THEN 1 END) "
        "AS violations",
        zero_violations("loaded sources with CronJobs but no last load", "total"),
        "Loaded is decided by a successful run, which dates it; loaded without a date "
        "means the catalogue job did not read events.etl_run.",
    ),

    # ---- ESEF facts in the stats store (load_esef_facts; 2026-12-05) --------
    Assertion(
        "stats.esef_one_primary_report", STATS,
        "Each filer's period has exactly one primary ESEF report", BLOCK, "stats",
        _esef_guarded("violations",
                      "SELECT count(*) AS violations FROM (SELECT lei, period_end "
                      "FROM esef.report GROUP BY lei, period_end "
                      "HAVING count(*) FILTER (WHERE is_primary) <> 1) x"),
        zero_violations("filer-periods without exactly one primary report"),
        "esef.latest_fact and esef.primary_fact read primary reports only: none hides "
        "the period, two count it twice. The loader recomputes the flag at the end of every run; a "
        "violation means a run died between loading and marking.",
    ),
    Assertion(
        "stats.esef_numbers_parse", STATS,
        "Every numeric ESEF fact loaded this week has its number", BLOCK, "stats",
        _esef_guarded("violations",
                      "SELECT count(*) AS violations FROM esef.fact f "
                      "WHERE f.report_id IN (SELECT report_id FROM esef.report "
                      "WHERE loaded_at > now() - interval '8 days') "
                      "AND f.kind = 'n' AND f.value IS NOT NULL AND f.value_num IS NULL "
                      "AND f.value !~ '^[(]ix[A-Za-z]+Error[)]$'"),
        zero_violations("numeric facts whose value did not parse"),
        "value_num is what sums and comparisons read; a number kept only as text is "
        "invisible to them. Nil facts (no value) are fine, and so are the source's "
        "markers for a filer's broken tag, e.g. (ixTransformValueError): there was no "
        "number to read. Only the last week's loads are checked, as reports never change "
        "once loaded.",
    ),
    Assertion(
        "stats.esef_currency_mistags_few", STATS,
        "Few filers restate a figure under another currency", WARN, "stats",
        _esef_guarded("filers",
                      "WITH pbt AS (SELECT f.lei, r.period_end AS report_end, f.period_end, "
                      "f.unit, f.value_num FROM esef.primary_fact f JOIN esef.report r "
                      "USING (report_id) WHERE f.concept = 'ifrs-full:ProfitLossBeforeTax' "
                      "AND f.dims IS NULL AND f.unit LIKE 'iso4217:%') "
                      "SELECT count(DISTINCT a.lei) AS filers FROM pbt a JOIN pbt b "
                      "ON a.lei = b.lei AND a.period_end = b.period_end "
                      "AND a.report_end < b.report_end WHERE a.unit <> b.unit "
                      "AND a.value_num = b.value_num AND a.value_num <> 0"),
        in_band_once_loaded("filers", 0, 40,
                            "filers whose newer report gives the same figure in another currency"),
        "A newer report that gives the year before's figure with the same number in another "
        "currency is the filer's tagging error, not a change of presentation currency (that "
        "would translate the number). esef.latest_fact takes the newer report, so the wrong "
        "unit reaches the earlier year too. 17 filers on prod at the first load (2026-12-06), "
        "e.g. Reitir fasteignafélag's 2025 report in EUR for ISK figures. Far more would mean "
        "our unit handling broke.",
    ),
    Assertion(
        "stats.esef_french_reports_in_band", STATS,
        "The French ESEF reports are held", WARN, "stats",
        _esef_guarded("reports",
                      "SELECT count(*) AS reports FROM esef.report "
                      "WHERE country = 'FR' AND is_primary"),
        in_band_once_loaded("reports", 800, 3000, "primary French ESEF reports"),
        "France is the slice every environment loads (fontem-shared holds only it). "
        "The kept reports held 1,091 French ones when this was added (2026-12-05), about "
        "five years of ~250 filers. Far below: files not written or not loaded.",
    ),

    # ---- AMF threshold-crossing notices (load_amf_notices; 2026-12-07) -------
    Assertion(
        "stats.amf_crossings_read", STATS,
        "AMF crossing notices are read in full", WARN, "stats",
        _stats_guarded(_AMF_NOTICE, ("covered", "total"),
                       "SELECT count(*) FILTER (WHERE parse_status = 'full') AS covered, "
                       "count(*) AS total FROM amf.notice WHERE kind = 'crossing'"),
        min_coverage(0.85, "crossing notices read in full (issuer, declarant and a figure)"),
        "The parser reads the AMF's template; a notice it cannot read keeps its text but "
        "gives no holder or figure. 40 of 45 sampled notices across 2006-2026 read in full "
        "(gitops#823). A drop means the template changed.",
    ),
    Assertion(
        "stats.amf_percentages_in_range", STATS,
        "AMF percentages are between 0 and 100", BLOCK, "stats",
        _stats_guarded(_AMF_NOTICE, ("violations",),
                       "SELECT (SELECT count(*) FROM amf.crossing WHERE pct_capital NOT BETWEEN 0 "
                       "AND 100 OR pct_votes NOT BETWEEN 0 AND 100) + (SELECT count(*) FROM "
                       "amf.holding WHERE pct_capital NOT BETWEEN 0 AND 100 OR pct_votes NOT "
                       "BETWEEN 0 AND 100) + (SELECT count(*) FROM amf.position WHERE "
                       "pct_capital NOT BETWEEN 0 AND 100 OR pct_votes NOT BETWEEN 0 AND 100) "
                       "AS violations"),
        zero_violations("percentages outside 0..100"),
        "A percentage of capital or votes above 100 is a misread figure (a share count "
        "read as a percentage); the parser takes columns by the table's header.",
    ),
    Assertion(
        "stats.amf_text_present", STATS,
        "Every kept AMF notice has its text", BLOCK, "stats",
        _stats_guarded(_AMF_NOTICE, ("violations",),
                       "SELECT count(*) AS violations FROM amf.notice n WHERE coalesce(n.text, "
                       "'') = '' AND EXISTS (SELECT 1 FROM amf.document d WHERE d.notice_id = "
                       "n.notice_id AND d.bytes > 0)"),
        zero_violations("notices with a kept document but no text"),
        "The text is what the notice is read from and what SQL searches; a kept PDF that "
        "gave no text is a scanned or broken document to look at.",
    ),
    Assertion(
        "stats.amf_years_complete", STATS,
        "Each loaded year holds its AMF notices", WARN, "stats",
        _stats_guarded(_AMF_NOTICE, ("violations",),
                       "SELECT count(*) AS violations FROM (SELECT index_year FROM amf.notice "
                       "WHERE index_year BETWEEN 2006 AND extract(year FROM now())::int - 1 "
                       "GROUP BY index_year HAVING count(*) < 500) thin"),
        zero_violations("full years with fewer than 500 notices"),
        "BDIF holds 800 to 1,600 threshold notices a year from 2006 (gitops#823). A loaded "
        "year far below that was cut short (a fetch that stopped, a window too narrow).",
    ),

    # ---- TED notices kept whole (load_ted_notices; 2026-12-14) ---------------
    Assertion(
        "stats.ted_notices_every_month", STATS,
        "Every month of TED since 2011 is kept whole", WARN, "stats",
        _stats_guarded(_TED_SOURCE, ("violations",),
                       "SELECT count(*) AS violations FROM generate_series('2011-01-01'::date, "
                       "date_trunc('month', current_date - 45), '1 month') AS m "
                       "WHERE NOT EXISTS (SELECT 1 FROM ted.source s "
                       "WHERE s.name = to_char(m, 'YYYY-MM') AND s.notices > 10000)"),
        zero_violations("months without their notices"),
        "ted.source names every monthly package read. The leanest month since 2011 has some "
        "30,000 notices, and a package comes out within two weeks of the month's end, so a "
        "month missing after 45 days was not read (the object store, TED's server) or was "
        "cut short.",
    ),
    Assertion(
        "stats.ted_suppliers_have_a_town", STATS,
        "TED's suppliers are kept with their town", WARN, "stats",
        _stats_guarded(_TED_NOTICE, ("covered", "total"),
                       "SELECT count(town) AS covered, count(*) AS total "
                       "FROM ted.party TABLESAMPLE SYSTEM (0.1) WHERE 'winner' = ANY(roles)"),
        min_coverage(0.85, "sampled winning suppliers with a town"),
        "A supplier that gives no number is told from its namesakes by its town and postcode. "
        "Measured on 320 notices of 2012 to 2026: 91% in 2012, all since 2021. Far fewer "
        "means an address is read from the wrong element. A 0.1% sample of pages.",
    ),

    # ---- France's regulated information (load_info_financiere; 2026-12-16) -----
    Assertion(
        "stats.infofin_index_fresh", STATS,
        "The index of France's regulated information is current", WARN, "stats",
        _stats_guarded(_INFOFIN_UNIT, ("violations",),
                       "SELECT count(*) AS violations FROM (SELECT max(sent_to_amf) AS newest "
                       "FROM infofin.unit) x WHERE newest < now() - interval '4 days'"),
        zero_violations("days-old index"),
        "DILA publishes units every business day (about 100 a day); the newest held older "
        "than four days means the daily export stopped or came back empty.",
    ),
    Assertion(
        "stats.infofin_units_have_a_file", STATS,
        "Every unit of regulated information names its file", WARN, "stats",
        _stats_guarded(_INFOFIN_UNIT, ("violations", "total"),
                       "SELECT count(*) FILTER (WHERE file IS NULL OR type_code IS NULL) "
                       "AS violations, count(*) AS total FROM infofin.unit"),
        zero_violations("units without a file or type", total_key="total"),
        "DILA's metadata requires the file and primary type of every unit; one without them "
        "was read from the wrong field of the export. The title is not required: 24 units "
        "of 2009 (agent TOT) are published without one (prod, 2026-12-17).",
    ),
    Assertion(
        "stats.infofin_esef_reports_kept", STATS,
        "Every ESEF annual report of France's regulated information is kept", WARN, "stats",
        _stats_guarded(_INFOFIN_FILE, ("violations", "total"),
                       "SELECT count(*) FILTER (WHERE f.file IS NULL) AS violations, "
                       "count(*) AS total FROM infofin.unit u LEFT JOIN infofin.file f "
                       "ON f.file = u.file AND f.status = 200 WHERE u.format = 'zip' "
                       "AND u.sent_to_amf < now() - interval '2 days'"),
        zero_violations("ESEF zips not kept", total_key="total"),
        "The annual reports' ESEF zips are fetched first (src/infofin/cache.py) and feed "
        "the financial statements; one not kept two days on was refused by DILA or the "
        "object store failed.",
    ),
    Assertion(
        "stats.infofin_pdfs_read", STATS,
        "Every kept PDF of France's regulated information was read for its numbers", WARN, "stats",
        _stats_guarded(_INFOFIN_READ, ("violations", "total"),
                       "SELECT count(*) FILTER (WHERE d.file IS NULL) AS violations, "
                       "count(*) AS total FROM infofin.file f LEFT JOIN infofin.doc_read d "
                       "ON d.file = f.file WHERE f.status = 200 "
                       "AND lower(right(f.file, 4)) = '.pdf' "
                       "AND f.fetched_at < now() - interval '2 days'"),
        zero_violations("kept PDFs not read", total_key="total"),
        "The run that keeps a PDF reads it for the official numbers it prints "
        "(src/infofin/reading.py); one left out for two days means the numbers step failed "
        "or the object store lost the file.",
    ),
    Assertion(
        "stats.infofin_pdfs_readable", STATS,
        "PDFs of France's regulated information open without damage", WARN, "stats",
        _stats_guarded(_INFOFIN_READ, ("covered", "total"),
                       "SELECT count(*) FILTER (WHERE status IN ('read', 'no_text')) AS covered, "
                       "count(*) AS total FROM infofin.doc_read"),
        min_coverage(0.99, "PDFs read that opened"),
        "3 of a 4,974 sample were damaged and 4% are scans without text (2026-12-21). Far "
        "more that do not open, or that crash the reader, means pdfium or the store broke.",
    ),
    Assertion(
        "stats.infofin_share_counts_read", STATS,
        "The notices of shares and votes since 2019 give a dated share count", WARN, "stats",
        _stats_guarded(_INFOFIN_SHARE_COUNT, ("covered", "total"),
                       "SELECT count(*) FILTER (WHERE EXISTS (SELECT 1 FROM infofin.share_count c "
                       "WHERE c.file = f.file AND c.shares IS NOT NULL "
                       "AND c.count_date IS NOT NULL)) AS covered, count(*) AS total "
                       "FROM infofin.doc_facts f WHERE f.kind = 'share_count' "
                       "AND EXISTS (SELECT 1 FROM infofin.unit u WHERE u.file = f.file "
                       "AND u.transmitted >= '2019-01-01')"),
        min_coverage(0.7, "notices with a dated share count"),
        "About 83% of a sample of 900 notices do (info-financiere-parser 0.1, 2026-12-21); "
        "most others are other announcements filed under this heading. Far fewer means the "
        "reader broke.",
    ),
    Assertion(
        "stats.infofin_share_counts_consistent", STATS,
        "The share counts read hold together", WARN, "stats",
        _stats_guarded(_INFOFIN_SHARE_COUNT, ("covered", "total"),
                       "SELECT count(*) FILTER (WHERE consistent) AS covered, count(*) AS total "
                       "FROM infofin.share_count WHERE consistent IS NOT NULL"),
        min_coverage(0.97, "share counts whose votes fit their shares"),
        "Net votes are no more than gross, and no share has more than two votes. 99% of the "
        "sample fits; some notices do swap the two counts. Far fewer means numbers are read "
        "under the wrong heading.",
    ),
    Assertion(
        "stats.infofin_buybacks_read", STATS,
        "The buyback notices since 2019 give positions, flows, trades or a programme", WARN,
        "stats",
        _stats_guarded(_INFOFIN_BUYBACK, ("covered", "total"),
                       "SELECT count(*) FILTER (WHERE f.status = 'read') AS covered, "
                       "count(*) AS total FROM infofin.doc_facts f WHERE f.kind = 'buyback' "
                       "AND EXISTS (SELECT 1 FROM infofin.unit u WHERE u.file = f.file "
                       "AND u.transmitted >= '2019-01-01')"),
        min_coverage(0.6, "buyback notices read"),
        "48 of 60 notices neither the reader's rules nor its hold-out had seen gave something "
        "(info-financiere-parser 0.2, 2026-12-21); 5 of the others say nothing to read. Far "
        "fewer means the reader broke.",
    ),
    Assertion(
        "stats.infofin_buyback_checks_hold", STATS,
        "The checks buyback notices allow mostly hold", WARN, "stats",
        _stats_guarded(_INFOFIN_BUYBACK, ("covered", "total"),
                       "SELECT count(*) FILTER (WHERE (c->>'held')::boolean) AS covered, "
                       "count(*) AS total FROM infofin.buyback b, "
                       "jsonb_array_elements(b.checks) c"),
        min_coverage(0.8, "buyback checks that hold"),
        "Day rows against printed totals, previous + bought - sold against current shares, "
        "programme amounts. Some fail in the notice itself (a meeting caps the amount lower); "
        "far more failing means rows are read under the wrong heading.",
    ),
    Assertion(
        "stats.infofin_shareholder_tables_add_up", STATS,
        "The owners' tables read from annual reports add up", WARN, "stats",
        _stats_guarded(_INFOFIN_SHAREHOLDER, ("covered", "total"),
                       "SELECT count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM "
                       "jsonb_each(t.checks) c WHERE c.value = 'false')) AS covered, "
                       "count(*) AS total FROM infofin.shareholder_table t"),
        min_coverage(0.85, "owners' tables whose every check holds"),
        "The reader keeps a table only if its shares or percentages add up to the total "
        "(info-financiere-parser 0.3); a votes column off by under 1% is kept and marked. Far "
        "fewer holding means columns are given to the wrong date or field.",
    ),
    Assertion(
        "stats.infofin_holders_say_who_they_are", STATS,
        "The owners' tables say whether each holder is a person, a family or a company", WARN,
        "stats",
        _stats_guarded(_INFOFIN_SHAREHOLDER, ("covered", "total"),
                       "SELECT count(*) FILTER (WHERE h.party IS NOT NULL) AS covered, "
                       "count(*) AS total FROM infofin.shareholder h "
                       "JOIN infofin.doc_facts f ON f.file = h.file AND f.kind = 'shareholder' "
                       "AND f.version >= 2 WHERE h.kind = 'holder'"),
        min_coverage(0.6, "named holders a person, a family or a company"),
        "info-financiere-parser 0.4 tells a holder by the words of its name (a title or a "
        "given name, \"famille\", a legal form or a word of the trade); of the 5,316 holder "
        "rows of 2026-12-25, 73% showed one. Persons and families never go to the graph, so far "
        "fewer means the reader or its list of given names broke.",
    ),
    Assertion(
        "stats.infofin_annual_reports_with_owners", STATS,
        "Annual reports since 2015 give an owners' table", WARN, "stats",
        _stats_guarded(_INFOFIN_SHAREHOLDER, ("covered", "total"),
                       "SELECT count(*) FILTER (WHERE EXISTS (SELECT 1 FROM "
                       "infofin.shareholder_table t WHERE t.file = f.file)) AS covered, "
                       "count(*) AS total FROM infofin.doc_facts f WHERE f.kind = 'shareholder' "
                       "AND EXISTS (SELECT 1 FROM infofin.unit u WHERE u.file = f.file "
                       "AND u.transmitted >= '2015-01-01')"),
        min_coverage(0.25, "annual reports with an owners' table"),
        "Not every file filed as an annual report has one (separate volumes, bond issuers, "
        "mutual banks): of 85 reports read by hand, 48 had one in readable form. Far fewer "
        "than a quarter means the reader broke.",
    ),
    Assertion(
        "stats.infofin_units_on_graph", STATS,
        "Every unit of regulated information is on the graph", WARN, "stats",
        _stats_guarded(_INFOFIN_EMITTED, ("violations", "total"),
                       "SELECT count(*) FILTER (WHERE e.agent IS NULL) AS violations, "
                       "count(*) AS total FROM infofin.unit u LEFT JOIN infofin.emitted e "
                       "USING (agent, uin) WHERE u.loaded_at < now() - interval '2 days'"),
        zero_violations("units never emitted", total_key="total"),
        "Each unit becomes a Disclosure (system fr-info-financiere) in the run that reads "
        "it; one left out for two days means the graph step failed.",
    ),
    Assertion(
        "stats.infofin_issuer_lei_linked", STATS,
        "Regulated information without an LEI is filed by the company its issuer's LEI names",
        WARN, "stats",
        _stats_guarded(_INFOFIN_EMITTED, ("violations", "total"),
                       "WITH one AS (SELECT issuer, min(lei) AS lei FROM infofin.unit "
                       "WHERE lei IS NOT NULL AND issuer IS NOT NULL GROUP BY issuer "
                       "HAVING count(DISTINCT lei) = 1), "
                       "linked AS (SELECT DISTINCT u.lei FROM infofin.unit u "
                       "JOIN infofin.emitted e USING (agent, uin) "
                       "WHERE u.lei IS NOT NULL AND e.company IS NOT NULL) "
                       "SELECT count(*) FILTER (WHERE e.company IS NULL) AS violations, "
                       "count(*) AS total FROM infofin.unit u "
                       "JOIN infofin.emitted e USING (agent, uin) "
                       "JOIN one o ON o.issuer = u.issuer JOIN linked l ON l.lei = o.lei "
                       "WHERE u.lei IS NULL AND o.lei <> 'EVK05KS7XY1DEII3R011' "
                       "AND u.loaded_at < now() - interval '2 days'"),
        zero_violations("units without an LEI left unfiled though their issuer's only LEI "
                        "is on the graph", total_key="total"),
        "DILA's units carry LEIs from February 2019; an issuer's older units give none and "
        "are filed by the only LEI it gives on its other units (src/infofin/graph.py). "
        "Measured on prod (2026-12-20): 47,125 units of 381 issuers, Sanofi, TotalEnergies "
        "and EDF among them. One left unfiled means the issuer look-up broke. The LEI "
        "excluded is graph.NOT_ISSUERS (an LEI issuer's, given by Solvay Finance).",
    ),
    Assertion(
        "coverage.infofin_recent_units_filed_by", COVERAGE,
        "Recent regulated information of French listed companies is filed by a company",
        WARN, "cypher",
        "MATCH (d:Disclosure {system: 'fr-info-financiere'}) WHERE d.year >= 2021 "
        "RETURN count(d) AS total, "
        "count(CASE WHEN EXISTS { (d)-[:FILED_BY]->() } THEN 1 END) AS covered",
        min_coverage(0.9, "units since 2021 FILED_BY a company"),
        "Measured on prod before the load (2026-12-16): 95.9% of the units since 2021 name "
        "an issuer the graph holds by LEI or by an ISIN listed for one company (59% of all "
        "units: before 2018 issuers rarely gave an LEI and FIRDS does not list delisted "
        "shares). Far fewer means the LEI or ISIN look-up broke.",
    ),
    Assertion(
        "coverage.infofin_older_units_filed_by", COVERAGE,
        "Regulated information from before 2019 is filed by a company",
        WARN, "cypher",
        "MATCH (d:Disclosure {system: 'fr-info-financiere'}) WHERE d.year < 2019 "
        "RETURN count(d) AS total, "
        "count(CASE WHEN EXISTS { (d)-[:FILED_BY]->() } THEN 1 END) AS covered",
        min_coverage(0.65, "units before 2019 FILED_BY a company"),
        "These units give no LEI. On prod (2026-12-21) 49.6% had a company by ISIN or by "
        "their issuer's later LEI, and the numbers their PDFs print (src/infofin/issuers.py) "
        "add 73,000 units of 418 issuers: 71%. Far fewer means the reader or the choice of "
        "the company broke.",
    ),
    Assertion(
        "values.infofin_one_filer", VALUES,
        "A unit of regulated information is filed by one company",
        WARN, "cypher",
        "MATCH (d:Disclosure {system: 'fr-info-financiere'}) "
        "WITH d, COUNT { (d)-[:FILED_BY]->() } AS filers "
        "RETURN count(d) AS total, count(CASE WHEN filers > 1 THEN 1 END) AS violations",
        zero_violations("units filed by several companies", "total"),
        "The sink adds FILED_BY and never takes one away: when what names a unit's company "
        "changes (a new LEI, another number in most documents), the old edge stays and has "
        "to be removed by hand. None on prod on 2026-12-21.",
    ),

    # ---- INPI filed annual accounts (load_inpi_accounts; 2026-12-11) ---------
    Assertion(
        "stats.inpi_accounts_keys", STATS,
        "Every INPI filing has a SIREN and a closing date", BLOCK, "stats",
        _stats_guarded(_INPI_ACCOUNT, ("violations",),
                       f"SELECT count(*) AS violations FROM inpi.account WHERE {_INPI_BAD_KEYS}"),
        zero_violations("filings without a 9-digit SIREN or a closing date"),
        "A filing is found by its company's SIREN and read by its closing date; without "
        "either it is unreachable. The loader skips such filings, so one here is a loader "
        "fault. A partial index answers the count (src/inpi/accounts.py BAD_KEYS).",
    ),
    Assertion(
        "stats.inpi_accounts_public_share", STATS,
        "Most INPI filings are public", WARN, "stats",
        _stats_guarded(_INPI_ACCOUNT, ("covered", "total"),
                       "SELECT count(*) FILTER (WHERE code_confidentialite = 0) AS covered, "
                       "count(*) AS total FROM inpi.account TABLESAMPLE SYSTEM (0.5) "
                       "WHERE NOT deleted"),
        min_coverage(_INPI_PUBLIC_FLOOR,
                     "sampled filings public in full (codeConfidentialite 0)"),
        "Small companies may withhold the income statement (code 2) or the auditor's report "
        "(4); those that file confidentially are not in the stock at all. The stock of "
        "2026-03-20: 76% of 6.6M filings public in full, 23% code 2, 0.7% code 4. Far "
        "fewer means codes misread or INPI changed what it publishes. A 0.5% sample of "
        "pages.",
    ),
    Assertion(
        "stats.inpi_balance_sheets_balance", STATS,
        "INPI balance sheets balance", WARN, "stats",
        _stats_guarded(_INPI_ACCOUNT, ("hits", "total"),
                       "WITH s AS (SELECT CASE type_bilan WHEN 'S' THEN "
                       "inpi.item(items, '110', 3) ELSE inpi.item(items, 'CO', 3) END AS assets, "
                       "CASE type_bilan WHEN 'S' THEN inpi.item(items, '180', 3) "
                       "ELSE inpi.item(items, 'EE', 1) END AS liabilities "
                       "FROM inpi.account TABLESAMPLE SYSTEM (0.5) "
                       "WHERE NOT deleted AND type_bilan IN ('C', 'S', 'K')) "
                       "SELECT count(*) FILTER (WHERE abs(assets - liabilities) > "
                       "greatest(1000, 0.01 * abs(assets))) AS hits, count(*) AS total "
                       "FROM s WHERE assets IS NOT NULL AND liabilities IS NOT NULL"),
        max_ratio(_INPI_UNBALANCED_MAX, "sampled balance sheets whose totals differ by over 1%"),
        "Total assets (net, this year) equal liabilities and equity: inpi.key_figures reads "
        "them from different codes and columns (C and K: CO m3 against EE m1; S: 110 m3 "
        "against 180 m3), so a sheet that does not balance is a misread column or a "
        "keying error at the registry. A 0.5% sample of pages.",
    ),
    Assertion(
        "stats.inpi_accounts_recent", STATS,
        "INPI holds recent accounts", WARN, "stats",
        _stats_guarded(_INPI_ACCOUNT, ("newest_year",),
                       "SELECT extract(year FROM max(date_cloture))::int AS newest_year "
                       "FROM inpi.account WHERE date_cloture <= current_date"),
        year_within_once_loaded("newest_year", 2, "newest closing year held"),
        "Companies file within seven months of closing and INPI publishes a new stock "
        "about yearly; a newest closing more than two years back means the stock was not "
        "refreshed (the CronJob's --fetch, INPI's FTP).",
    ),

    Assertion(
        "refs.amf_owns_in_range", REFS,
        "AMF OWNS edges carry percentages between 0 and 100", BLOCK, "cypher",
        "MATCH ()-[r:OWNS]->() WHERE r.source_dataset = 'amf-bdif' AND "
        "(r.pct_capital < 0 OR r.pct_capital > 100 OR r.pct_votes < 0 OR r.pct_votes > 100) "
        "RETURN count(r) AS violations",
        zero_violations("AMF stakes outside 0..100"),
        "load_amf_notices emits each holder's latest declared stake (src/amf/graph.py); a "
        "percentage outside 0..100 is a misread figure that reached the graph.",
    ),
    Assertion(
        "coverage.amf_owns_listed_issuer", COVERAGE,
        "AMF OWNS edges point at listed companies", WARN, "cypher",
        "MATCH ()-[r:OWNS]->(c:Company) WHERE r.source_dataset = 'amf-bdif' "
        "RETURN count(r) AS total, "
        "count(CASE WHEN EXISTS { (c)-[:LISTED_AS]->(:Listing) } THEN 1 END) AS covered",
        min_coverage(0.6, "AMF stakes whose company has a listing"),
        "Issuers are found by ISIN through LISTED_AS; one minted from its name instead is a "
        "company the graph does not list (delisted since, or a listing we lack). A drop means "
        "the ISIN lookup stopped finding them.",
    ),
    Assertion(
        "refs.sameas_confidence_range", REFS,
        "SAME_AS.confidence is within [0,1]", BLOCK, "cypher",
        # One range index per relationship type (an index cannot span two),
        # so the two halves seek separately.
        "CALL () { MATCH ()-[r:SAME_AS]->() WHERE r.confidence < 0 OR r.confidence > 1 "
        "RETURN count(r) AS a } "
        "CALL () { MATCH ()-[r:SAME_AS_CANDIDATE]->() WHERE r.confidence < 0 "
        "OR r.confidence > 1 RETURN count(r) AS b } RETURN a + b AS violations",
        zero_violations("out-of-range SAME_AS confidences"),
        "Consolidator confidences are probabilities; out-of-range values mean a broken rule, not "
        "a strong match. Both relationship types carry the confidence: proposals are where a "
        "broken rule shows up first, since almost everything stays a proposal.",
    ),
    Assertion(
        "refs.sameas_not_contradicted", REFS,
        "No SAME_AS between a pair marked NOT_SAME_AS", BLOCK, "cypher",
        "MATCH (a)-[:SAME_AS]-(b) WHERE EXISTS { (a)-[:NOT_SAME_AS]-(b) } "
        "RETURN count(*) AS violations",
        zero_violations("assertions contradicting a correction"),
        "A :NOT_SAME_AS is an operator's correction of an equivalence that was published and "
        "found wrong. If a :SAME_AS survives alongside it, either the retraction did not apply "
        "or a rule re-asserted the pair — and the wrong owl:sameAs is back in Virtuoso.",
    ),
    Assertion(
        "refs.declined_candidate_not_reproposed", REFS,
        "No pending candidate for a declined or corrected pair", BLOCK, "cypher",
        "MATCH (a)-[r:SAME_AS_CANDIDATE]-(b) "
        "WHERE coalesce(r.status, 'pending') = 'pending' "
        "AND EXISTS { (a)-[:NOT_SAME_AS]-(b) } "
        "RETURN count(*) AS violations",
        zero_violations("re-proposed pairs a human already settled"),
        "The rules are deterministic and the sweeper re-runs them over every entity forever, so "
        "a decision that does not block re-proposal is undone on the next pass. This is the "
        "assertion that catches the review queue silently refilling with settled pairs.",
    ),
    # ---- Register-number SAME_AS (consolidator exact_register_number_match,
    # Zucman Z15, gitops#782). The rule merges on a national register number
    # or a VAT that embeds one; these hold every assertion to that premise.
    Assertion(
        "refs.register_sameas_numbers_agree", REFS,
        "Every register-number SAME_AS joins two companies whose numbers agree", BLOCK, "cypher",
        "MATCH (a:Company)-[r:SAME_AS {rule: 'exact_register_number_match'}]->(b:Company) "
        "WITH [x IN [a.registered_as, b.registered_as] | toUpper(replace(replace(replace(replace("
        "replace(coalesce(x, ''), ' ', ''), '\u00a0', ''), '.', ''), '-', ''), '/', ''))] AS n, "
        "[x IN [toUpper(coalesce(a.vat, '')), toUpper(coalesce(b.vat, ''))] | "
        "CASE WHEN x =~ 'BE[1-9][0-9]{8}' THEN 'BE0' + substring(x, 2) ELSE x END] AS v "
        "WHERE NOT (n[0] <> '' AND n[0] = n[1]) "
        "AND NOT (n[1] <> '' AND v[0] CONTAINS n[1]) "
        "AND NOT (n[0] <> '' AND v[1] CONTAINS n[0]) "
        "RETURN count(*) AS violations",
        zero_violations("register-number SAME_AS whose numbers disagree"),
        "The rule asserts only on the same register number in one country, or on a VAT that "
        "is the other company's register number (a Belgian VAT of before 2005 lacks the number's "
        "leading 0). An assertion that meets neither was made on something else: a regression "
        "in the rule, or a number edited after the merge.",
    ),
    Assertion(
        "refs.register_sameas_one_lei", REFS,
        "No company joins two LEIs through register-number SAME_AS", BLOCK, "cypher",
        "MATCH (x:Company)-[r1:SAME_AS {rule: 'exact_register_number_match'}]-(c:Company)"
        "-[r2:SAME_AS {rule: 'exact_register_number_match'}]-(y:Company) "
        "WHERE x.lei IS NOT NULL AND y.lei IS NOT NULL AND x.lei < y.lei "
        "RETURN count(*) AS violations",
        zero_violations("register companies joining two LEIs"),
        "Two LEIs are two legal entities. A register number two LEIs carry (a duplicate LEI, "
        "an umbrella and its sub-fund) is only proposed; shared on 2026-11-23 showed the "
        "failure this catches: each of two LEIs merged the one register company.",
    ),
    Assertion(
        "refs.lobbying_filedby_when_matched", REFS,
        "Lobbying disclosure with company_gmr_id has a FILED_BY edge", BLOCK, "cypher",
        "MATCH (d:Disclosure {system:'eu-lobbying'}) WHERE d.company_gmr_id IS NOT NULL "
        "AND NOT (d)-[:FILED_BY]->(:Company) "
        "AND NOT (d)-[:FILED_BY]->(:InvestmentFund) "
        "RETURN count(*) AS violations",
        zero_violations("matched disclosures with dropped FILED_BY"),
        "Silent relationship-drop guard (backlog #7): a set "
        "company_gmr_id must materialise an edge.",
    ),
    Assertion(
        "values.lobbying_one_filer", VALUES,
        "A lobbying entry is filed under one record", WARN, "cypher",
        "MATCH (d:Disclosure {system:'eu-lobbying'}) WHERE COUNT { (d)-[:FILED_BY]->() } > 1 "
        "RETURN count(*) AS violations",
        zero_violations("lobbying entries filed under two records"),
        "Since 2026-12 each registrant's entry is filed under its own record (fontem-api "
        "load_eu_lobbying) and the sink keeps one FILED_BY per entry: a second one is a "
        "name match left over from the old loader, or a sink that adds instead of moving. "
        "A warning until every environment has replayed the register with records.",
    ),
    Assertion(
        "values.lobbying_organisation_has_record", VALUES,
        "Every registered organisation's entry is filed under its record", WARN, "cypher",
        "MATCH (d:Disclosure {system:'eu-lobbying'}) "
        "WHERE coalesce(d.detail_active, true) "
        "AND d.detail_category <> 'Self-employed individuals' "
        "AND NOT (d)-[:FILED_BY]->(:Company) "
        "RETURN count(*) AS violations",
        zero_violations("organisations' entries with no record"),
        "An entry with no record is one no consolidator rule can link to the company it is: "
        "the 15,140 registrants of 2026-12-26 that showed as lobbyists beside their companies.",
    ),
    Assertion(
        "refs.disclosure_company_resolves", REFS,
        "Disclosure.company_gmr_id resolves to a real Company", BLOCK, "cypher",
        "MATCH (d:Disclosure) WHERE d.company_gmr_id IS NOT NULL "
        "AND NOT EXISTS { (c:Company {gmr_id: d.company_gmr_id}) } "
        "AND NOT EXISTS { (f:InvestmentFund {gmr_id: d.company_gmr_id}) } "
        "RETURN count(*) AS violations",
        zero_violations("dangling company_gmr_id references"),
        "A company_gmr_id that resolves to no node is a dangling attribution — the UI would "
        "render a dead link.",
    ),

    # ---- Family C: value sanity (BLOCK, except the accounting identity) ---
    Assertion(
        "values.contract_value_nonneg", VALUES,
        "Contract.value_eur is never negative", BLOCK, "cypher",
        "MATCH (c:Contract) WHERE c.value_eur < 0 "
        "AND coalesce(c.value_quality_flag, '') <> 'concession_negative' "
        "RETURN count(*) AS violations",
        zero_violations("negative contract values"),
        "Negative award totals are ingest artifacts (sign errors, corrigenda mis-parses), never "
        "real prices.",
    ),
    Assertion(
        "values.contract_implausible_guard", VALUES,
        "Contracts above €50B are flagged value_low_confidence", BLOCK, "cypher",
        "MATCH (c:Contract) WHERE c.value_eur > 50000000000 "
        "AND coalesce(c.value_low_confidence, false) = false RETURN count(*) AS violations",
        zero_violations("implausibly large contracts not low-confidence-flagged"),
        "The €7M→€7B aircraft class of bug: an outlier magnitude must carry a confidence flag.",
    ),
    Assertion(
        "values.confidence_range", VALUES,
        "value_confidence is within [0,1]", BLOCK, "cypher",
        "MATCH (c:Contract) WHERE c.value_confidence IS NOT NULL "
        "AND (c.value_confidence < 0 OR c.value_confidence > 1) RETURN count(*) AS violations",
        zero_violations("out-of-range value_confidence"),
        "value_confidence is a probability; outside [0,1] the scorer misfired.",
    ),
    Assertion(
        "values.confidence_formula", VALUES,
        "value_confidence = consistency × plausibility", BLOCK, "cypher",
        # Driven by contract_value_confidence (every confidence is >= 0):
        # 22 s instead of a 62 s label scan that timed out under load.
        "MATCH (c:Contract) USING INDEX c:Contract(value_confidence) "
        "WHERE c.value_confidence >= 0 "
        "AND c.value_confidence_consistency IS NOT NULL "
        "AND c.value_confidence_plausibility IS NOT NULL "
        "AND abs(c.value_confidence - "
        "c.value_confidence_consistency * c.value_confidence_plausibility) > 0.011 "
        "AND coalesce(c.value_quality_flag, '') <> 'concession_negative' "
        "RETURN count(*) AS violations",
        zero_violations("contracts whose confidence breaks its own formula"),
        "confidence must equal consistency*plausibility; drift means the scorer and its stored "
        "parts disagree.",
    ),
    Assertion(
        "values.currency_iso", VALUES,
        "Contract.value_currency is a known ISO-4217 code", BLOCK, "cypher",
        f"MATCH (c:Contract) WHERE c.value_currency IS NOT NULL "
        f"AND NOT c.value_currency IN {_ISO_LIST_CYPHER} RETURN count(*) AS violations",
        zero_violations("contracts with an unrecognised currency"),
        "A currency outside ISO-4217 cannot be FX-converted; those values silently drop out of "
        "EUR aggregates.",
    ),
    Assertion(
        "values.contract_pubdate_not_future", VALUES,
        "Contract.publication_date is not in the future", BLOCK, "cypher",
        # One day of slack: TED stamps publication dates in Brussels time
        # (+01:00/+02:00), so notices legitimately carry tomorrow's date
        # while this cluster is still on yesterday in UTC. Anything beyond
        # that skew is a real parser artifact.
        "MATCH (c:Contract) WHERE c.publication_date IS NOT NULL "
        "AND c.publication_date > toString(date() + duration({days: 1})) "
        "RETURN count(*) AS violations",
        zero_violations("future-dated contracts"),
        "A publication date more than a day ahead cannot be a timezone effect; it is a parser "
        "artifact and corrupts time-series panels.",
    ),
    Assertion(
        "values.financialyear_year_range", VALUES,
        "FinancialYear.year is within [1990, current+1]", BLOCK, "cypher",
        "MATCH (f:FinancialYear) WHERE f.year IS NOT NULL "
        "AND (f.year < 1990 OR f.year > date().year + 1) RETURN count(*) AS violations",
        zero_violations("financial years out of plausible range"),
        "Financial years outside a plausible range are XBRL parsing artifacts.",
    ),
    Assertion(
        "values.lobby_cost_band", VALUES,
        "Lobbying detail_cost_max >= detail_cost_min", BLOCK, "cypher",
        "MATCH (d:Disclosure) WHERE d.detail_cost_min IS NOT NULL "
        "AND d.detail_cost_max IS NOT NULL "
        "AND d.detail_cost_max < d.detail_cost_min RETURN count(*) AS violations",
        zero_violations("inverted lobby spend bands"),
        "Lobby-spend bands are (low<=high) ranges by definition; inversions are register parsing "
        "bugs.",
    ),
    Assertion(
        "values.nuts_level", VALUES,
        "NUTSRegion.level is in {0,1,2,3}", BLOCK, "cypher",
        "MATCH (n:NUTSRegion) WHERE NOT n.level IN [0, 1, 2, 3] RETURN count(*) AS violations",
        zero_violations("NUTS regions with an invalid level"),
        "NUTS levels are 0-3 by the Eurostat standard; anything else corrupts geographic rollups.",
    ),
    Assertion(
        "values.accounting_identity", VALUES,
        "FinancialYear assets ≈ liabilities + equity (±2%)", WARN, "cypher",
        "MATCH (f:FinancialYear) WHERE f.total_assets IS NOT NULL "
        "AND f.total_liabilities IS NOT NULL AND f.equity IS NOT NULL AND f.total_assets > 0 "
        "AND abs(f.total_assets - (f.total_liabilities + f.equity)) / f.total_assets > 0.02 "
        "RETURN count(*) AS violations",
        zero_violations("financial years that break the balance-sheet identity"),
        "Filings legitimately restate; warn (investigative signal) rather than block.",
    ),
    Assertion(
        "values.deregistered_lobbyist_name_redacted", VALUES,
        "Deregistered lobbyists carry no name (GDPR redaction)", BLOCK, "cypher",
        "MATCH (d:Disclosure {system:'eu-lobbying'}) WHERE d.detail_active = false "
        "AND ((d.detail_name IS NOT NULL AND d.detail_name <> '[deregistered]') "
        "OR (d.title IS NOT NULL AND d.title <> '[deregistered]')) "
        "RETURN count(*) AS violations",
        zero_violations("deregistered lobbyists still carrying a name"),
        "Privacy guard: once a registrant drops off the upstream lawful basis we "
        "keep trends, not identities. A real name on a tombstoned record is a "
        "GDPR leak — the dereg path must redact name + title.",
    ),
    Assertion(
        "values.active_lobbyist_has_name", VALUES,
        "Active lobbyists have a real (non-redacted) name", BLOCK, "cypher",
        "MATCH (d:Disclosure {system:'eu-lobbying'}) "
        "WHERE coalesce(d.detail_active, true) = true "
        "AND (d.detail_name IS NULL OR d.detail_name = '[deregistered]') "
        "RETURN count(*) AS violations",
        zero_violations("active lobbyists missing a name"),
        "Coverage: a currently-registered lobbyist must be identifiable. A missing "
        "or already-redacted name on an active record means dropped or "
        "wrongly-tombstoned data.",
    ),

    # ---- Family D: pipeline integrity (WARN, events store) ----------------
    Assertion(
        "pipeline.neo4j_sink_lag", PIPELINE,
        "neo4j_sink is caught up to the events head", WARN, "sql",
        "SELECT (SELECT max(seq) FROM events.entity_events) - last_seq AS lag "
        "FROM events.consumer_offsets WHERE consumer_name = 'neo4j_sink'",
        le_threshold("lag", 1000, "lag"),
        "The served graph is the neo4j_sink projection; large lag means the graph is stale.",
    ),
    Assertion(
        "pipeline.neo4j_deadletter", PIPELINE,
        "neo4j_sink has no dead-lettered events", WARN, "sql",
        "SELECT count(*) AS violations FROM events.dead_letter WHERE consumer = 'neo4j_sink' "
        f"AND {_NOT_GAP}",
        zero_violations("neo4j_sink dead-letters"),
        "Dead-lettered events are recorded-but-unapplied graph writes; growth means a live "
        "rendering bug.",
    ),
    Assertion(
        "pipeline.deadletter_total", PIPELINE,
        "Total dead-letter backlog is small", WARN, "sql",
        f"SELECT count(*) AS dl FROM events.dead_letter WHERE {_NOT_GAP}",
        le_threshold("dl", 100, "dead-letters"),
        "Total parked events across consumers; the threshold flags a new failure class, the bulk "
        "is triaged history.",
    ),
    Assertion(
        "pipeline.deadletter_empty", PIPELINE,
        "No consumer has any dead-lettered events", WARN, "sql",
        f"SELECT (SELECT count(*) FROM events.dead_letter WHERE {_NOT_GAP}) AS violations, "
        "coalesce((SELECT string_agg(consumer || '=' || n::text, ', ' "
        "ORDER BY n DESC) FROM (SELECT consumer, count(*) AS n "
        f"FROM events.dead_letter WHERE {_NOT_GAP} GROUP BY consumer) s), '') AS detail",
        zero_with_detail("dead-lettered events"),
        "A dead-lettered event is a recorded-but-unapplied write the sink skipped after max "
        "retries. Zero-tolerance: any entry is an unprojected fact or a live rendering bug. Unlike "
        "deadletter_total's triaged-history cap, this holds the queue at empty; detail names the "
        "offending consumer(s) and their backlog.",
    ),
    Assertion(
        "pipeline.late_commits_read", PIPELINE,
        "No event committed after a consumer passed its seq is left unread", WARN, "sql",
        "SELECT count(*) AS violations, coalesce(string_agg(DISTINCT d.consumer, ', '), '') "
        "AS detail FROM events.dead_letter d "
        f"WHERE NOT ({_NOT_GAP}) AND d.first_failed_at < now() - interval '30 minutes' "
        "AND EXISTS (SELECT 1 FROM events.entity_events e WHERE e.seq = d.seq)",
        zero_with_detail("events committed after their seqs were passed and not yet read"),
        "A consumer waits up to 30 minutes for a seq still in flight, then passes it and records "
        "it in dead_letter ('gap: ...'); fontem-events 0.8.0 replays the ones that commit later "
        "every five minutes. One older than half an hour is a write the graph does not have. "
        "On 2026-12-20 GLEIF's one 106-minute transaction lost 11,424 company updates that way. "
        "WARN as the family is; Uptime Kuma's 'events: late commits' monitor is the alarm.",
    ),
    Assertion(
        "pipeline.stuck_runs", PIPELINE,
        "No etl_run stuck 'running' beyond 6h", WARN, "sql",
        "SELECT count(*) AS violations FROM events.etl_run "
        "WHERE status = 'running' AND started_at < now() - interval '6 hours'",
        zero_violations("ETL runs stuck in 'running'"),
        "Runs stuck in 'running' are crashed pods (OOM/SIGKILL) that never closed their row; "
        "they hide real failures.",
    ),

    # ---- Family E: freshness (WARN, events store) -------------------------
    Assertion(
        "freshness.sources_within_cadence", FRESHNESS,
        "Each source ran successfully within its cadence", WARN, "sql",
        _cadence_freshness_query(),
        zero_with_detail("stale sources"),
        "Makes 'great data quality in staging' enforceable: a source past its cadence is flagged.",
    ),

    # ---- TED tender-integrity (procurement-integrity initiative) ----------
    Assertion(
        "values.contract_bidder_count_positive", VALUES,
        "Awarded contracts have tenders_received >= 1", BLOCK, "cypher",
        "MATCH (c:Contract) WHERE c.tenders_received IS NOT NULL "
        "AND c.tenders_received < 1 RETURN count(*) AS violations",
        zero_violations("contracts with a non-positive bidder count"),
        "An awarded contract had at least one bidder; 0 is corrupt parsing.",
    ),
    Assertion(
        "coverage.contract_procedure_type_2026", COVERAGE,
        "2026 TED contracts carry procedure_type (>=80%)", WARN, "cypher",
        # TED only: France's most common procedure (adaptée) has no eForms type.
        "MATCH (c:Contract) WHERE c.publication_date >= '2026-01-01' AND c.source IS NULL "
        "RETURN count(*) AS total, count(c.procedure_type) AS covered",
        min_coverage(0.80, "procedure_type"),
        "procedure_type is always in eForms; low coverage means the loader "
        "or re-ingest hasn't populated it yet.",
    ),
    # ---- Era guards: the class of bug that hid for years ------------------
    # The 2026-only bidder check below passed at 59% while 2020-2022 sat at
    # exactly 0% — 40,600 contracts with no bidder data at all, because the
    # legacy TED dialects were never parsed. A published analysis then
    # reported those competed contracts as Hungarian "non-disclosure". A
    # coverage bar on one recent year cannot see a dead era; these can.
    Assertion(
        "coverage.no_year_without_bidder_data", COVERAGE,
        "No year of awards has zero bidder coverage", BLOCK, "cypher",
        "MATCH (c:Contract) WHERE c.publication_date >= '2011-01-01' "
        "WITH left(c.publication_date, 4) AS yr, count(*) AS n, "
        "     count(c.tenders_received) AS covered "
        "WHERE n >= 500 "
        "RETURN count(*) AS total, "
        "       count(CASE WHEN covered = 0 THEN 1 END) AS violations",
        zero_violations("years with 0% bidder coverage", "total"),
        "A year with hundreds of awards and not one bidder count is never the "
        "buyers going quiet in unison — it is a dialect we cannot parse. TED "
        "publishes the figure as ReceivedSubmissionsStatistics (eForms), "
        "NB_TENDERS_RECEIVED (F03_2014) or OFFERS_RECEIVED_NUMBER (R2.0.7). "
        "Zero for a whole year means one of those is going unread.",
    ),
    Assertion(
        "coverage.no_year_of_modifications_without_awards", COVERAGE,
        "No year holds modifications but no awards", BLOCK, "cypher",
        "MATCH (n:Notice) WHERE n.publication_date >= '2011-01-01' "
        "WITH left(n.publication_date, 4) AS yr, "
        "     count(CASE WHEN n.notice_kind = 'award' THEN 1 END) AS awards, "
        "     count(CASE WHEN n.notice_kind = 'modification' THEN 1 END) AS mods "
        "WHERE mods >= 100 "
        "RETURN count(*) AS total, "
        "       count(CASE WHEN awards = 0 THEN 1 END) AS violations",
        zero_violations("years with modifications but no awards", "total"),
        "Contracts are amended, so a year with modifications had awards too. "
        "Holding one without the other means the award load never ran for that "
        "era (2020-2022 sat like this: 94k modifications, zero awards), which "
        "silently strips both the bidder data and the original award value.",
    ),
    Assertion(
        "coverage.contract_bidder_count_2026", COVERAGE,
        "2026 contracts carry tenders_received (>=40%)", WARN, "cypher",
        "MATCH (c:Contract) WHERE c.publication_date >= '2026-01-01' "
        "RETURN count(*) AS total, count(c.tenders_received) AS covered",
        min_coverage(0.40, "bidder count"),
        "Bidder count drives the single-bidder indicator; some notices omit "
        "the submission statistics, so the bar is lower than procedure_type.",
    ),
    Assertion(
        "coverage.cohesion_min_projects", COVERAGE,
        "EU cohesion (Kohesio) carries a meaningful project count (>=150k)",
        WARN, "cypher",
        "MATCH (d:Disclosure {system:'eu-cohesion'}) RETURN count(d) AS found",
        at_least("found", 150000, "cohesion disclosures"),
        "Kohesio 2021-27 across all 27 members is far more than the broken "
        "partial load. A low count means countries failed to download and "
        "were silently skipped (load_eu_knowledge_graph.py swallows the "
        "per-country HTTPError and still exits success).",
    ),
    Assertion(
        "coverage.cohesion_country_coverage", COVERAGE,
        "EU cohesion spans >=20 of 27 members (>=50 beneficiaries each)",
        WARN, "cypher",
        "MATCH (d:Disclosure {system:'eu-cohesion'})-[:FILED_BY]->(c:Company) "
        "WHERE c.country IS NOT NULL "
        "WITH c.country AS country, count(*) AS n WHERE n >= 50 "
        "RETURN count(country) AS found",
        at_least("found", 20, "EU members with >=50 cohesion beneficiaries"),
        "Silent per-country download failures drop big members (Italy is "
        "absent; AUT/DNK/HRV/LUX/ROU/SWE land ~1 record). A real load "
        "reaches most of the 27.",
    ),
    Assertion(
        "coverage.cohesion_beneficiary_linkage", COVERAGE,
        "EU cohesion beneficiaries link into the company graph (>=20%)",
        WARN, "cypher",
        "MATCH (d:Disclosure {system:'eu-cohesion'})-[:FILED_BY]->(c:Company) "
        "WITH DISTINCT c, size([(c)--() | 1]) AS degree "
        "WITH count(c) AS total, "
        "sum(CASE WHEN degree > 1 THEN 1 ELSE 0 END) AS covered "
        "RETURN total, covered",
        min_coverage(0.20, "cohesion beneficiaries connected to the graph"),
        "Beneficiary gmr_id is minted via a bespoke kohesio_ben:Q<qid> scheme "
        "no other loader uses, so beneficiaries are isolated twins with no "
        "link to the canonical company graph - cohesion spend can't be joined "
        "to TED / GLEIF / financials.",
    ),
    Assertion(
        "values.cohesion_no_unnamed_collapse", VALUES,
        "No cohesion beneficiary collapsed into a 'nan'/empty-name company",
        BLOCK, "cypher",
        "MATCH (c:Company)<-[:FILED_BY]-(d:Disclosure {system:'eu-cohesion'}) "
        "WHERE toLower(trim(coalesce(c.name, ''))) IN "
        "['nan', '', 'n/a', 'none', 'null', '-'] "
        "WITH c, count(DISTINCT d.detail_beneficiary_qid) AS qids "
        "WHERE qids > 1 "
        "RETURN count(DISTINCT c) AS violations",
        zero_violations("distinct cohesion beneficiaries collapsed under one "
                        "missing-name node"),
        "Kohesio writes missing names as 'nan'; minting from_name('nan') merges "
        "distinct beneficiaries (different QIDs) into one node. The loader keys "
        "the unnamed by their QID so they stay separate -- this flags a "
        "missing-name node only when it still spans >1 distinct beneficiary "
        "QID (the collapse signature), not the legitimately-unnamed-but-"
        "distinct nodes that mere emptiness would over-count.",
    ),

    # ---- Trading venues (load_venues, ISO 10383 MIC list) ------------------
    Assertion(
        "coverage.venues_loaded", COVERAGE,
        "The ISO 10383 list is in the graph: at least 2,500 venues",
        WARN, "cypher",
        "MATCH (v:Venue) RETURN count(v) AS found",
        at_least("found", 2500, "venues"),
        "The list held 2,893 MICs, expired ones included, on 2026-11-23, and "
        "MICs are never deleted from it. Fewer means a load that failed or "
        "events the sink never applied.",
    ),
    Assertion(
        "refs.venue_segments_have_their_operator", REFS,
        "Every market segment's operating MIC is a venue",
        BLOCK, "cypher",
        "MATCH (v:Venue {level: 'SGMT'}) "
        "WHERE NOT EXISTS { MATCH (:Venue {mic: v.operating_mic}) } "
        "RETURN count(v) AS violations, "
        "reduce(s = '', m IN collect(v.mic)[..20] | "
        "s + CASE s WHEN '' THEN '' ELSE ', ' END + m) AS detail",
        zero_with_detail("segments whose operating MIC is not a venue"),
        "ISO 10383 publishes every operating MIC its segments name; one "
        "missing means a partial load.",
    ),
    Assertion(
        "coverage.listing_mics_are_venues", COVERAGE,
        "Listings that name a MIC name one the ISO 10383 list has",
        WARN, "cypher",
        "MATCH (l:Listing) WHERE l.mic IS NOT NULL "
        "WITH l, EXISTS { MATCH (:Venue {mic: l.mic}) } AS known "
        "RETURN count(l) AS total, sum(CASE WHEN known THEN 1 ELSE 0 END) AS covered",
        min_coverage(0.99, "listings whose MIC is a venue"),
        "On 2026-11-23 the 373,253 listings with a MIC used 155 MICs, all "
        "in the list. A MIC the list does not have is a producer writing "
        "something else (an exchange code) into the field.",
    ),

    # ---- Venues' Yahoo mapping (map_venues) and the listings it prices ----
    # The first run (2026-11-23) mapped 165 venues, 67 with a Yahoo suffix.
    # Yahoo or OpenFIGI changing what they answer would take venues out of
    # the price layer silently: these hold the mapping to what it was.
    Assertion(
        "coverage.venues_yahoo_mapped", COVERAGE,
        "At least 50 trading venues have a Yahoo suffix",
        WARN, "cypher",
        "MATCH (v:Venue) WHERE v.yahoo_suffix IS NOT NULL RETURN count(v) AS found",
        at_least("found", 50, "venues with a Yahoo suffix"),
        "67 on 2026-11-23. Fewer means map_venues lost answers (Yahoo's or "
        "OpenFIGI's API changed, or the run failed half-way); every listing on "
        "a venue that lost its suffix drops out of the price universe.",
    ),
    Assertion(
        "values.venue_yahoo_codes_consistent", VALUES,
        "A venue's Yahoo-quoted codes are among its OpenFIGI codes",
        BLOCK, "cypher",
        "MATCH (v:Venue) WHERE v.yahoo_codes IS NOT NULL "
        "AND any(c IN v.yahoo_codes WHERE NOT c IN coalesce(v.openfigi_codes, [])) "
        "RETURN count(v) AS violations, "
        "reduce(s = '', m IN collect(v.mic)[..20] | "
        "s + CASE s WHEN '' THEN '' ELSE ', ' END + m) AS detail",
        zero_with_detail("venues with Yahoo codes that are not theirs"),
        "map_venues confirms only codes it found on the venue, so a confirmed code "
        "outside openfigi_codes means the producer and the sink disagree about the "
        "fields; the export would price listings under a code the venue does not have.",
    ),
    Assertion(
        "values.yahoo_exchange_one_operator", VALUES,
        "Each Yahoo exchange belongs to one venue operator",
        WARN, "cypher",
        "MATCH (v:Venue) WHERE v.yahoo_exchange IS NOT NULL "
        "WITH v.yahoo_exchange AS ex, collect(DISTINCT coalesce(v.operating_mic, v.mic)) AS ops "
        "WHERE size(ops) > 1 "
        "RETURN count(*) AS violations, "
        "reduce(s = '', x IN collect(ex + ' ' + reduce(t = '', o IN ops | t + o + '/'))[..10] | "
        "s + CASE s WHEN '' THEN '' ELSE ', ' END + x) AS detail",
        zero_with_detail("Yahoo exchanges claimed by several operators"),
        "map_venues gives a Yahoo exchange to the venue whose name it matches best. "
        "Two operators with one exchange is the cross-listing trap (Vienna answered "
        "with Madrid's quotes; trading platforms with London's).",
    ),
    Assertion(
        "golden.venue_yahoo_suffixes", GOLDEN,
        "London, Paris, Xetra, NYSE and Lisbon have their Yahoo suffixes",
        WARN, "cypher",
        "MATCH (v:Venue) WHERE [v.mic, v.yahoo_suffix] IN "
        "[['XLON', 'L'], ['XPAR', 'PA'], ['XETR', 'DE'], ['XNYS', ''], ['XLIS', 'LS']] "
        "RETURN count(v) AS found",
        at_least("found", 5, "of 5 known venue suffixes"),
        "Canary for the venue mapping: Yahoo quotes London as .L, Paris .PA, Xetra "
        ".DE, NYSE bare and Lisbon .LS. One missing means a major market's listings "
        "lost their prices.",
    ),
    Assertion(
        "golden.filing_currencies", GOLDEN,
        "Known filers' years are in their own currencies", WARN, "cypher",
        "UNWIND [['9d2d9b38-844e-57dc-b350-30241dab71d0', 2024, 'EUR'], "
        "['5fa9aa2b-a33a-55d6-9496-bca94903be49', 2025, 'HUF'], "
        "['ba5be2bb-3caa-50d7-8809-704afb8eea69', 2024, 'PLN'], "
        "['4a2bbcfa-a23f-575f-aff5-33c7193e221e', 2024, 'CNY'], "
        "['8a52d9dd-1d35-5a7b-b339-7f176298f5fc', 2024, 'USD']] AS e "
        "MATCH (:Company {gmr_id: e[0]})-[:REPORTED]->(f:FinancialYear {year: e[1]}) "
        "WHERE f.currency = e[2] RETURN count(f) AS found",
        at_least("found", 5, "of 5 known filing currencies"),
        "Canary for the filing currency: Mota-Engil reports in EUR, ENEFI in HUF, "
        "Fabryki Mebli Forte in PLN (ESEF); Fangdd in CNY and Apple in USD (EDGAR). "
        "One missing means a loader stopped passing the currency on, or read "
        "another one.",
    ),
    Assertion(
        "golden.filing_figures_in_one_currency", GOLDEN,
        "A filer's figures stay in its report's currency", WARN, "cypher",
        "MATCH (:Company {gmr_id: '4a2bbcfa-a23f-575f-aff5-33c7193e221e'})"
        "-[:REPORTED]->(fangdd:FinancialYear {year: 2024}) "
        "MATCH (:Company {gmr_id: '5fa9aa2b-a33a-55d6-9496-bca94903be49'})"
        "-[:REPORTED]->(enefi:FinancialYear {year: 2025}) "
        "RETURN CASE WHEN fangdd.eps = 3.45 THEN 1 ELSE 0 END "
        "+ CASE WHEN enefi.eps IS NULL THEN 1 ELSE 0 END AS found",
        at_least("found", 2, "of 2 mixed-currency filings read in one currency"),
        "Fangdd files every figure in CNY and again in USD; its 2024 EPS is "
        "CNY 3.45, not the USD 0.47 translation. ENEFI reports in HUF but tags "
        "its EPS as EUR per share; that EPS must stay out. Either failing means "
        "amounts in two currencies are mixed on one year again.",
    ),
    Assertion(
        "values.eps_scale_consistent", VALUES,
        "Few companies' EPS jumps in scale between years (<=15%)", WARN, "cypher",
        "MATCH (c:Company)-[:REPORTED]->(f:FinancialYear) "
        "WHERE f.year >= date().year - 5 AND f.eps IS NOT NULL AND f.eps <> 0 "
        "AND f.net_income IS NOT NULL AND f.net_income / f.eps > 0 "
        "WITH c, collect(f.net_income / f.eps) AS shares WHERE size(shares) >= 2 "
        "WITH c, reduce(mx = 0.0, s IN shares | CASE WHEN s > mx THEN s ELSE mx END) "
        "/ reduce(mn = 1e30, s IN shares | CASE WHEN s < mn THEN s ELSE mn END) AS spread "
        "RETURN count(c) AS total, count(CASE WHEN spread > 20 THEN 1 END) AS hits",
        max_ratio(0.15, "companies whose implied share count jumps >20x"),
        "Net income / EPS is the share count; a jump of more than 20x between "
        "years is a reverse split or, mostly, EPS in another scale (Beazley's "
        "2025 report: 149.4 'USD', cents). Price ratios skip such years "
        "(trusted_implied_shares); 11.6% of ESEF and 7.3% of EDGAR companies on "
        "2026-11-24. More means a loader started mis-scaling per-share figures.",
    ),
    Assertion(
        "coverage.esef_previous_fiscal_year_loaded", COVERAGE,
        "Last fiscal year's ESEF reports are in the graph (>=1,500)", WARN, "cypher",
        "WITH CASE WHEN date().month >= 7 THEN date().year - 1 ELSE date().year - 2 END AS fy "
        "MATCH (f:FinancialYear {source: 'esef'}) WHERE f.year = fy "
        "RETURN count(f) AS found",
        at_least("found", 1500, "ESEF financial years for the last fiscal year"),
        "Annual reports for a fiscal year are filed by May; from July the year "
        "must be loaded (2,341 for 2025 in November 2026). On 2026-11-22 the "
        "fetcher's summaries had never been loaded (load_eu_listings ran before "
        "them), and stale summaries kept 2025 out of the graph.",
    ),
    Assertion(
        "coverage.edgar_previous_fiscal_year_loaded", COVERAGE,
        "Last fiscal year's EDGAR 10-K/20-F figures are in the graph (>=3,000)",
        WARN, "cypher",
        "WITH CASE WHEN date().month >= 7 THEN date().year - 1 ELSE date().year - 2 END AS fy "
        "MATCH (f:FinancialYear {source: 'edgar'}) WHERE f.year = fy "
        "RETURN count(f) AS found",
        at_least("found", 3000, "EDGAR financial years for the last fiscal year"),
        "4,125 for 2025 in November 2026 (5,535 for 2024). Fewer means the "
        "companyfacts download or load_us_financials stopped.",
    ),
    Assertion(
        "pipeline.home_listing_currency_known", PIPELINE,
        "Home listings with prices say their currency (>=90%)", WARN, "prices",
        "home_currency_ratio",
        lambda row: (
            row.get("home_currency_ratio") is None
            or float(row["home_currency_ratio"]) >= 0.9,
            f"home_currency_ratio={row.get('home_currency_ratio')} "
            f"({row.get('home_symbols_with_currency')} of "
            f"{row.get('home_symbols_with_data')})",
        ),
        "A company's P/E, P/B and market cap convert its home listing's prices "
        "into its filing's currency, and only when the fetcher has recorded the "
        "listing's currency (fetcher CURRENCY phase, #126). Below this, many "
        "companies show no ratios.",
    ),
    Assertion(
        "coverage.financialyear_currency_recent", COVERAGE,
        "Recent financial years say which currency their amounts are in (>=95%)",
        WARN, "cypher",
        "MATCH (f:FinancialYear) WHERE f.year >= date().year - 3 "
        "RETURN count(f) AS total, count(f.currency) AS covered",
        min_coverage(0.95, "financial years with a currency"),
        "ESEF summaries carry each report's currency since esef-data-fetcher #23, "
        "EDGAR years since fontem-api #704. Without it the page can't label the "
        "amounts and no price ratio is computed. A drop means a loader stopped "
        "passing it on.",
    ),
    Assertion(
        "values.financialyear_currency_iso", VALUES,
        "FinancialYear.currency is an ISO 4217 code", BLOCK, "cypher",
        "MATCH (f:FinancialYear) WHERE f.currency IS NOT NULL "
        "AND NOT f.currency =~ '[A-Z]{3}' RETURN count(f) AS violations",
        zero_violations("financial years with a non-ISO currency"),
        "A price code like GBp (pence) on a filing would make every converted "
        "price a hundred times off.",
    ),
    Assertion(
        "pipeline.listing_currencies_convertible", PIPELINE,
        "Every currency listings are quoted in converts", WARN, "prices",
        "listing_currencies_unconvertible",
        lambda row: (
            not row.get("listing_currencies_unconvertible"),
            f"no rates for: {row.get('listing_currencies_unconvertible')}"
            if row.get("listing_currencies_unconvertible")
            else f"{len(row.get('listing_currencies') or [])} currencies convert",
        ),
        "Price ratios convert a listing's price into its filing's currency with "
        "the currency service. A code it can't convert (a new minor unit such as "
        "Kuwait's KWF beside GBp/ZAc/ILA) leaves those companies without ratios.",
    ),
    Assertion(
        "pipeline.listing_currency_known", PIPELINE,
        "Listings with prices say what currency they are in (>=90%)",
        WARN, "prices",
        "listing_currency_ratio",
        lambda row: (
            row.get("listing_currency_ratio") is None
            or float(row["listing_currency_ratio"]) >= 0.9,
            f"listing_currency_ratio={row.get('listing_currency_ratio')} "
            f"({row.get('listing_symbols_with_currency')} of "
            f"{row.get('listing_symbols_with_data')})",
        ),
        "The fetcher records the currency Yahoo quotes each symbol in from "
        "2026-11-23, on the symbol's next download; the API shows a listing's "
        "price in it. Without it the page falls back to dollars, as it did "
        "for Mota-Engil's euros. A drop means yfinance stopped saying.",
    ),
    Assertion(
        "pipeline.universe_home_in_own_country", PIPELINE,
        "Most priced entities have their home listing in their own country (>=85%)",
        WARN, "prices",
        "universe_home_own_country_ratio",
        lambda row: (
            row.get("universe_home_own_country_ratio") is None
            or float(row["universe_home_own_country_ratio"]) >= 0.85,
            f"universe_home_own_country_ratio={row.get('universe_home_own_country_ratio')} "
            f"({row.get('universe_home_own_country')} of {row.get('universe_symbols')})",
        ),
        "93% on 2026-11-23 (21,085 of 22,540). A home market's venue losing its "
        "Yahoo suffix moves its companies' price to a foreign line (Mota-Engil to "
        "Budapest in the first calibration).",
    ),
    Assertion(
        "pipeline.listing_unlinks_quiet", PIPELINE,
        "Few listing links withdrawn in the last week (<=500)",
        WARN, "sql",
        # The job's own summary ("N links unlinked, M contradicting left for
        # review"): entity_events has no index on event_type, and counting
        # the events scans the log. A dry run's summary ends "(dry run)" and
        # does not match: it emitted nothing.
        "SELECT coalesce(max(substring(summary from "
        "'^([0-9]+) links unlinked, [0-9]+ contradicting left for review$')::int), 0) "
        "AS n FROM events.etl_run WHERE cronjob_name = 'etl-unlink-foreign-listings' "
        "AND status = 'success' AND started_at > now() - interval '8 days'",
        le_threshold("n", 500, "links unlinked by a run"),
        "unlink_foreign_listings withdrew 16,170 wrong links once (2026-11-23). "
        "load_openfigi no longer asks about other issuers' ISINs, so a week's "
        "unlinks should be a handful; hundreds mean the loader regressed.",
    ),

    # ---- EU Recovery Fund top-100 recipients (load_rrf_recipients) ---------
    # Each member state's newest export is the unit: a recipient that fell
    # out of a later top-100 keeps its older snapshot date and is not
    # compared. The loader writes the export's own per-country totals onto
    # every disclosure, so these checks hold the graph to the file.
    Assertion(
        "coverage.rrf_all_member_state_plans", COVERAGE,
        "EU Recovery Fund recipients cover all 27 member-state plans",
        WARN, "cypher",
        "MATCH (d:Disclosure {system:'eu-rrf'})-[:UNDER_PROGRAMME]->(p:Programme)"
        "-[:FINANCED_BY]->(:Fund {label:'Recovery and Resilience Facility'}) "
        "RETURN count(DISTINCT p) AS found",
        at_least("found", 27, "member-state recovery plans with recipients"),
        "The Scoreboard lists the 100 largest final recipients of all 27 "
        "member states. Fewer plans means the export or the load lost a "
        "country (DARC's August 2026 copy had only 20).",
    ),
    Assertion(
        "coverage.rrf_rows_per_member_state", COVERAGE,
        "Each member state's newest RRF export lists 95-110 recipient rows",
        WARN, "cypher",
        "MATCH (d:Disclosure {system:'eu-rrf'}) "
        "WITH d.detail_country AS c, collect(d) AS ds, "
        "max(d.detail_snapshot_date) AS latest "
        "UNWIND ds AS d WITH c, latest, d WHERE d.detail_snapshot_date = latest "
        "WITH c, sum(coalesce(d.detail_source_rows, 1)) AS rows "
        "WHERE rows < 95 OR rows > 110 "
        "RETURN count(*) AS violations, "
        "reduce(s = '', x IN collect(c + ' ' + toString(rows)) | "
        "s + CASE s WHEN '' THEN '' ELSE ', ' END + x) AS detail",
        zero_with_detail("member states outside 95-110 rows"),
        "Article 25a asks for the 100 largest; the 2026-11-22 export has "
        "99-106 rows per member state. Rows, not disclosures, because rows "
        "sharing an ID fold into one disclosure (Finland lists 13 offices "
        "under one business ID, 88 disclosures).",
    ),
    Assertion(
        "values.rrf_totals_match_the_export", VALUES,
        "RRF disclosures add up to their export's per-country count and euros (+-1%)",
        BLOCK, "cypher",
        "MATCH (d:Disclosure {system:'eu-rrf'}) "
        "WITH d.detail_country AS c, collect(d) AS ds, "
        "max(d.detail_snapshot_date) AS latest "
        "UNWIND ds AS d WITH c, latest, d WHERE d.detail_snapshot_date = latest "
        "WITH c, count(d) AS n, sum(d.detail_amount_eur) AS eur, "
        "max(d.detail_plan_recipients) AS want_n, max(d.detail_plan_total_eur) AS want_eur "
        "WHERE want_eur IS NULL OR n <> want_n OR abs(eur - want_eur) > 0.01 * want_eur "
        "RETURN count(*) AS violations, "
        "reduce(s = '', x IN collect(c + ' ' + toString(n) + '/' + "
        "coalesce(toString(want_n), '?')) | "
        "s + CASE s WHEN '' THEN '' ELSE ', ' END + x) AS detail",
        zero_with_detail("member states whose disclosures differ from their export"),
        "The loader stamps each disclosure with its member state's totals in "
        "the export it came from. A count or sum that differs means events "
        "the sink never applied, or a fold that went wrong; a missing total "
        "means a load that predates the stamp and must be re-run.",
    ),
    Assertion(
        "refs.rrf_disclosure_has_company_and_plan", REFS,
        "Every RRF disclosure is FILED_BY a Company and UNDER_PROGRAMME an RRF plan",
        BLOCK, "cypher",
        "MATCH (d:Disclosure {system:'eu-rrf'}) "
        "WHERE NOT (d)-[:FILED_BY]->(:Company) "
        "OR NOT (d)-[:UNDER_PROGRAMME]->(:Programme)-[:FINANCED_BY]->"
        "(:Fund {label:'Recovery and Resilience Facility'}) "
        "RETURN count(d) AS violations",
        zero_violations("RRF disclosures without a company or a plan"),
        "A recipient with no company cannot be joined to contracts or "
        "ownership; one with no plan drops out of every per-country total.",
    ),
    Assertion(
        "values.rrf_no_natural_persons", VALUES,
        "No RRF disclosure is a natural person's (no ID and a person-shaped name)",
        BLOCK, "cypher",
        "MATCH (d:Disclosure {system:'eu-rrf'})-[:FILED_BY]->(c:Company) "
        "WHERE d.detail_vat IS NULL AND d.detail_national_id IS NULL "
        "AND c.name =~ \"^[A-ZÀ-Ý][a-zà-ÿ'-]+( [A-ZÀ-Ý][a-zà-ÿ'-]+){1,3}$\" "
        # The loader's _ORG_WORDS (load_rrf_recipients), less its dotted
        # forms: keep the two lists in step or this flags a "Centre".
        "AND NOT c.name =~ \"(?i).*\\\\b(ltd|limited|plc|gmbh|ag|sa|spa|srl|bv|nv|oy|ab|as|kg|"
        "se|sarl|sas|zrt|kft|ministry|ministerium|ministerie|university|universit\\\\w*|"
        "council|authority|agency|foundation|fund|bank|board|office|department|"
        "institute|hospital|school|college|association|company|centre|center|"
        "municipality|city|region|service|services)\\\\b.*\" "
        "RETURN count(DISTINCT d) AS violations",
        zero_violations("RRF disclosures that look like a natural person's"),
        "Dargle stores no natural persons. The Scoreboard's identification "
        "column is for legal persons only, so a row without one whose name "
        "is shaped like a person's is dropped by the loader; this holds it "
        "to that.",
    ),

    # ---- Family G: golden facts (BLOCK, known-true ground truth) -----------
    # Relations/entities we KNOW are true and must exist. A missing one means
    # data loss (a silent drop), not just drift — so they block.
    Assertion(
        "golden.nuts_germany_exists", GOLDEN,
        "Germany (NUTS 'DE') is present", BLOCK, "cypher",
        "MATCH (n:NUTSRegion {code:'DE'}) RETURN count(*) AS found",
        at_least("found", 1, "DE regions"),
        "The NUTS classification is fixed; Germany must always resolve.",
    ),
    Assertion(
        "golden.nuts_germany_subdivided", GOLDEN,
        "Germany's NUTS-1 subdivisions are materialized (>=10)", BLOCK, "cypher",
        "MATCH (:NUTSRegion)-[:PART_OF]->(:NUTSRegion {code:'DE'}) "
        "RETURN count(*) AS found",
        at_least("found", 10, "DE children"),
        "Silent-drop canary for the NUTS hierarchy: Germany has 16 NUTS-1 regions.",
    ),
    Assertion(
        "golden.apple_company_exists", GOLDEN,
        "Apple Inc. (LEI HWUPKR0MPOU8FGXBT394) exists", BLOCK, "cypher",
        "MATCH (c:Company {lei:'HWUPKR0MPOU8FGXBT394'}) RETURN count(*) AS found",
        at_least("found", 1, "Apple nodes"),
        "A stable, well-known GLEIF entity must resolve to a Company.",
    ),
    Assertion(
        "golden.volkswagen_group_materialized", GOLDEN,
        "Volkswagen AG's subsidiary group is materialized (>=50)", BLOCK, "cypher",
        "MATCH (:Company)-[:SUBSIDIARY_OF]->(:Company {lei:'529900NNUPAGGOMPXZ31'}) "
        "RETURN count(*) AS found",
        at_least("found", 50, "VW subsidiaries"),
        "Silent-drop canary for GLEIF SUBSIDIARY_OF: VW AG had 207 subsidiaries.",
    ),

    # ----- Oracle: our computed indicators vs externally-published figures -----
    Assertion(
        "oracle.hungary_single_bidder_rate", ORACLE,
        "Hungary single-bidder rate matches the EC Single Market Scoreboard band",
        WARN, "cypher",
        "MATCH (c:Contract) WHERE c.country IN ['HUN', 'HU'] "
        "AND c.tenders_received IS NOT NULL "
        "AND coalesce(c.is_current, (c.notice_type IS NULL OR c.notice_type <> 'can-modif')) "
        "WITH count(*) AS sample, "
        "count(CASE WHEN c.tenders_received = 1 THEN 1 END) AS single "
        "RETURN sample, CASE WHEN sample > 0 THEN toFloat(single) / sample "
        "ELSE 0.0 END AS rate",
        oracle_band(0.20, 0.60, 100, "HU single-bidder"),
        "Oracle. The EC Single Market Scoreboard reports Hungary's "
        "single-bidder share among the highest in the EU (~30-45% across "
        "recent editions). Our independently-computed rate must land in that "
        "published band — if it drifts out, the suspect is our ingestion or "
        "the indicator logic, not Hungary. WARN until the historical TED "
        "backfill aligns our window with the EC's published years; the band "
        "is deliberately wide to tolerate the period gap.",
    ),
    Assertion(
        "oracle.eu_single_bidder_rate", ORACLE,
        "EU-wide single-bidder rate is in the EC-published range", WARN, "cypher",
        "MATCH (c:Contract) WHERE c.tenders_received IS NOT NULL "
        "AND coalesce(c.is_current, (c.notice_type IS NULL OR c.notice_type <> 'can-modif')) "
        "WITH count(*) AS sample, "
        "count(CASE WHEN c.tenders_received = 1 THEN 1 END) AS single "
        "RETURN sample, CASE WHEN sample > 0 THEN toFloat(single) / sample "
        "ELSE 0.0 END AS rate",
        oracle_band(0.05, 0.45, 1000, "EU single-bidder"),
        "Oracle. The EC reports the EU aggregate single-bidder share in the "
        "low-to-mid tens of percent. A rate outside this wide band means our "
        "bidder-count capture is systematically wrong (e.g. the 0-as-1 bug we "
        "fixed), not that the single market changed overnight.",
    ),
    # ---- FX exchange-rate health + new graph-integrity checks -------------
    Assertion(
        "keys.critical_indexes_present", KEYS,
        "Required Neo4j indexes exist for every sink-matched (label, key)",
        BLOCK, "cypher",
        # Every (label, property) the neo4j-sink MATCHes/MERGEs on must have a
        # covering index, else the MERGE degrades to an O(n) label scan. The
        # required set mirrors neo4j_sink._KEY_FIELD_BY_LABEL + the
        # extra_relationship targets (Listing.ticker, Authority.authority_id,
        # ...). Checked by (label, first-property), not index name, so a
        # differently-named index still satisfies it. Keep REQUIRED_INDEXES in
        # sync with the sink when it learns a new label; the count literal
        # below must equal the number of pairs listed.
        "SHOW INDEXES YIELD labelsOrTypes, properties "
        "WHERE labelsOrTypes IS NOT NULL AND [labelsOrTypes[0], properties[0]] IN "
        "[['Company','gmr_id'],['Contract','ted_notice_id'],"
        "['Authority','authority_id'],['Listing','ticker'],"
        "['SanctionedEntity','entity_id'],['Cpv','code'],"
        "['Disclosure','system'],['Programme','code'],"
        "['Fund','code'],['NUTSRegion','code']] "
        "RETURN 10 - count(DISTINCT [labelsOrTypes[0], properties[0]]) AS violations",
        zero_violations("missing required indexes"),
        "Every (label, key) the sink MATCHes/MERGEs on must be indexed. A "
        "missing index turns each MERGE into an O(n) label scan and the sink "
        "crawls — observed twice in prod (:Disclosure ~0/sec; "
        ":Authority(authority_id) a 13s relationship batch, ~150x slower "
        "drain). Derived from the sink key-field map + edge targets; this is a "
        "prod incident, not a nicety.",
    ),
    Assertion(
        "coverage.cohesion_programme_financed", COVERAGE,
        "Cohesion programmes are financed by a fund", WARN, "cypher",
        "MATCH (p:Programme) WHERE NOT (p)-[:FINANCED_BY]->(:Fund) "
        "RETURN count(*) AS violations",
        zero_violations("programmes with no FINANCED_BY fund"),
        "The cohesion model is (:CohesionProject)-[:UNDER_PROGRAMME]->"
        "(:Programme)-[:FINANCED_BY]->(:Fund). A programme with no fund means "
        "the per-system taxonomy label or the relationship emit regressed.",
    ),
    Assertion(
        "coverage.contract_currency_convertible", COVERAGE,
        "Contracts valued in a real currency convert to EUR", WARN, "cypher",
        "MATCH (c:Contract) WHERE c.value_currency =~ '[A-Z]{3}' "
        "AND c.value_original IS NOT NULL AND c.value_eur IS NULL "
        "RETURN count(*) AS violations",
        le_threshold("violations", 500, "contracts with an unconverted value"),
        "A real-currency value that didn't convert to EUR is invisible to "
        "every aggregate. MDL/MKD/UAH/RSD have no free rate source (a known "
        "gap); the threshold surfaces growth beyond the current ~300.",
    ),
    Assertion(
        "consistency.cellar_mirror_parity", CONSISTENCY,
        "Sampled works in the CELLAR mirror match the source term-for-term",
        WARN, "consistency", "CellarMirror",
        zero_with_detail("works differing from CELLAR (of 8 sampled)"),
        "The legislative mirror (graph mirror/cellar/eu) is a VERBATIM "
        "CDM copy — for random works the full work/expression/"
        "manifestation closure must match CELLAR exactly. This is the "
        "permanent form of the parity check that caught the export bug "
        "which silently dropped every work-level triple (gitops#290). "
        "A mismatch is mirror loss or source-side drift since the "
        "snapshot; the detail names the record either way.",
    ),
    # ── Value quarantine (withheld bad values stay withheld) ──────────
    Assertion(
        "values.quarantined_carries_no_value", VALUES,
        "Quarantined contracts carry no monetary props", BLOCK,
        "cypher",
        "MATCH (ct:Contract) WHERE ct.value_quarantined = true "
        "AND (ct.value_eur IS NOT NULL OR ct.value_original IS NOT NULL) "
        "RETURN count(ct) AS violations",
        zero_violations(),
        "The whole point of quarantine is that nobody downstream needs "
        "to remember a flag exists — a quarantined contract with a "
        "rendered value means the sink clear-path or the loader strip "
        "broke.",
    ),
    Assertion(
        "values.hard_flags_are_quarantined", VALUES,
        "Hard-flagged values are actually quarantined", BLOCK,
        "cypher",
        # Seek the ~26k flagged contracts on contract_value_quality_flag
        # instead of scanning 4.87M: 0.2 s, where the planner left alone
        # scanned contract_value_eur for 70 s and timed out under load.
        "MATCH (ct:Contract) USING INDEX ct:Contract(value_quality_flag) "
        "WHERE ct.value_quality_flag IN ['concession_negative',"
        "'unverified_single_signal','zero_value','implausible_magnitude'] "
        "AND ct.value_eur IS NOT NULL "
        "AND coalesce(ct.value_quarantined, false) = false "
        "AND (ct.value_quality_flag <> 'implausible_magnitude' "
        "OR ct.value_confidence < 0.05) "
        "RETURN count(ct) AS violations",
        zero_violations(),
        "A quarantine-tier value (categorical flags, or implausible "
        "below the confidence floor) still rendered means a "
        "pre-quarantine rendering escaped the backfill or a new emit "
        "path skipped the scorer. implausible_magnitude with "
        "confidence >= 0.05 legitimately keeps its value (mega-"
        "contracts) — that band is excluded here.",
    ),
    # ── Ingest cleaning stage (data-backlog Part 5) ──────────────────
    # The gate for the C1 prod cleanup: FAILS on the graph as it is and
    # PASSES once the junk entities are retracted and the cleaner (C2)
    # keeps new ones out.
    #
    # Only the UNAMBIGUOUS half of the name rules is a BLOCK gate: the
    # Italian award-decree phrases and a URL with a scheme (nobody is
    # named "https://contractaciopublica.cat/ca/detall-publicacio/...").
    # A bare "www." is deliberately NOT here - WWW.KOTVA.CZ a.s.,
    # www.heymountain.com GmbH and HTTPS OU are real companies trading
    # under their domain (226 prod names contain "http" at all), so a
    # gate that counted them could never reach zero however complete the
    # cleanup was. The loader's generic.name_contains_url rule makes that
    # distinction with the legal-form test, which Cypher cannot express.
    #
    # The full-text index does the seeking. The same predicate as a bare
    # `MATCH (c:Company) WHERE c.name =~ ...` scans all 3.6M companies and
    # blew the runner's transaction timeout every night, so the assertion
    # reported ERR rather than a number and the C1 gate did not exist.
    # Seeking the name index first and applying the regex to the
    # candidates answers in ~1.4 s. Measured against the full scan on
    # 2026-09-23 it finds 625 of 627 — the two it misses are names in
    # which none of these terms is a separate token, and a gate that runs
    # is worth more than two counts it cannot reach.
    Assertion(
        "values.company_name_is_not_notice_text", VALUES,
        "No Company is named after notice free text", BLOCK, "cypher",
        "CALL db.index.fulltext.queryNodes('company_name_ft', "
        "'determina OR aggiudicata OR sito OR https OR http') YIELD node "
        "WITH node WHERE node.name =~ "
        "'(?i).*gara aggiudicata.*|.*come da determina.*|.*determina n\\\\. ?[0-9].*"
        "|.*pubblicat[ao] sul sito.*|.*https?://.*' "
        "RETURN count(*) AS violations",
        zero_violations("companies named after notice text"),
        "Some notices put the award decree's free text ('Gara aggiudicata "
        "come da determina n. 543 del 2013 pubblicata sul sito ...') where "
        "the supplier's name belongs. Ingested as a company, that text "
        "attracts contracts and near-duplicate merges (6,683 asserted "
        "SAME_AS edges in one family). The cleaning stage withholds such "
        "suppliers at ingest; this assertion is the failing-before / "
        "passing-after gate for retracting the ones already in the graph.",
    ),
    # ── What the rescan has to prove ────────────────────────────────
    # These exist so the C8 reprocess campaign can be JUDGED rather than
    # assumed. Every one of them is red today for a defect fixed on
    # 2026-09-23/24, and the rescan is what turns it green; a count that
    # does not move is a fix that did not land. Each query was timed
    # against fontem-prod before it shipped, because the runner gives a
    # statement 90 s (db.transaction.timeout) and the first version of
    # values.company_name_is_not_notice_text blew it every night.
    Assertion(
        "grain.notice_belongs_to_one_contract", GRAIN,
        "Every :Notice hangs off exactly one :Contract", BLOCK, "cypher",
        "MATCH (x:Notice)-[r:NOTICE_OF]->() WITH x, count(r) AS k "
        "WHERE k > 1 "
        f"AND NOT x.ted_notice_id IN {cypher_list(NOTICE_ON_TWO_CONTRACTS)} "
        "RETURN count(*) AS violations",
        zero_violations("notices attached to more than one contract"),
        "A notice describes one contract, so NOTICE_OF is its one home. "
        "2,673 notices carry two edges on 2026-09-24, and every one of "
        "them has an edge whose entity key disagrees with the notice's "
        "own — the stale half. It happens when a notice is re-stamped "
        "onto another entity's chain and CHAIN_ADOPT_CYPHER then refuses "
        "to merge the two entities because the old one has an award of "
        "its own outside the chain (right: merging would fuse unrelated "
        "contracts). Nothing removes the edge it left behind. The rollup "
        "then lets BOTH entities claim that notice as canonical, which "
        "is where duplicate contracts come from: 123 pairs today, with "
        "the remaining 2,550 able to surface as their chains grow. The "
        "notices in known_exceptions.NOTICE_ON_TWO_CONTRACTS are verified "
        "source contradictions and are not counted.",
    ),
    Assertion(
        "values.company_name_is_not_a_placeholder_family", VALUES,
        "No Company is named after a buyer's placeholder phrase", BLOCK,
        "cypher",
        "CALL db.index.fulltext.queryNodes('company_name_ft', "
        "'bijlage OR annexe OR anexo OR allegato OR bilaga OR anlage OR "
        "attached OR suppliers OR attributaires OR auftragnehmer OR "
        "ondernemingen OR leveranciers OR operatori OR ditte OR "
        "applicable OR toepassing OR dotyczy OR angabe') YIELD node "
        "WITH node WHERE toLower(node.name) =~ "
        "'.*(zie bijlage|voir annexe|voir liste|ver anexo|vedi allegato"
        "|se bilaga|siehe anlage|siehe anhang|see attached|see annex"
        "|various suppliers|multiple suppliers|several suppliers"
        "|plusieurs attributaires|mehrere auftragnehmer"
        "|meerdere ondernemingen|diverse leveranciers|vari operatori"
        "|diversi operatori|varie ditte|not applicable"
        "|niet van toepassing|nie dotyczy|keine angabe).*' "
        "RETURN count(*) AS violations",
        zero_violations("companies named after a placeholder phrase"),
        "The named junk families of src/etl/cleaning/lexicon.py, asked of "
        "the graph instead of the ingest: a buyer writing 'zie bijlage' or "
        "'Keine Angabe' where the supplier's name belongs. The cleaning "
        "stage withholds them at ingest, so after the reprocess campaign "
        "only entities minted before it should remain — and the C1 cleanup "
        "removes those. 155 on 2026-09-24, the day the families shipped. "
        "The phrase list mirrors the lexicon; extend both together.",
    ),
    Assertion(
        "values.framework_id_is_normalised", VALUES,
        "Every framework_id is a canonical grouping key", BLOCK, "cypher",
        # A register's framework numbers are its own ("decp-fr:…:2021AC-04").
        "MATCH (c:Contract) WHERE c.source IS NULL AND c.framework_id IS NOT NULL AND ("
        "c.framework_id =~ '^0[0-9]*-[0-9]{4}$' OR "
        "c.framework_id =~ '.*-[0-9]{2}$' OR "
        "c.framework_id =~ '^0+$') "
        "RETURN count(*) AS violations",
        zero_violations("framework keys that are not canonical"),
        "framework_id groups every award notice of one framework "
        "agreement, so both ends have to normalise to the same string: a "
        "publication number without its zero padding (TED's own index "
        "returns nothing for 00536632-2024 and two notices for "
        "536632-2024) and a notice UUID without its -NN version suffix. "
        "A zero-only number is not a key at all but a placeholder the "
        "buyer typed, and it would pull every notice carrying the same "
        "placeholder into one fabricated framework — prod held '0-2026' "
        "until eforms-parser 0.13.1 rejected it.",
    ),
    Assertion(
        "coverage.framework_key_present", COVERAGE,
        "Framework contracts published since 2025 carry a framework key "
        "(>=70%)", WARN, "cypher",
        "MATCH (c:Contract) WHERE c.source IS NULL AND c.is_framework = true "
        "AND c.publication_date >= '2025-01-01' "
        "RETURN count(*) AS total, count(c.framework_id) AS covered",
        min_coverage(0.70, "framework key"),
        "The eForms OPT-100 reference is what lets the award notices of "
        "one framework find each other. Measured on TED itself, it is "
        "carried by 89.4% of framework-flagged award notices for 2025 and "
        "98.3% for 2026 (2024 only 28.8%, nothing before), so a healthy "
        "graph lands well above this bar once the notices are reprocessed. "
        "274 of 105,738 on 2026-09-24 — every one of them ingested since "
        "the loader learned to read it. WARN, because coverage is a "
        "property of what buyers published, not of our correctness.",
    ),
    Assertion(
        "grain.entity_quarantine_follows_canonical_notice", GRAIN,
        "No :Contract is quarantined while its canonical notice is not",
        BLOCK, "cypher",
        "MATCH (e:Contract) WHERE e.value_quarantined = true "
        "MATCH (e)<-[:NOTICE_OF]-(x:Notice) WHERE x.is_current = true "
        "AND coalesce(x.value_quarantined, false) = false "
        "RETURN count(*) AS violations",
        zero_violations("entities carrying a stale quarantine marker"),
        "A contract entity's value story must come from one notice — the "
        "canonical one. A marker an older notice left behind, over a value "
        "a newer healthy notice supplied, is the entity claiming to be "
        "quarantined and valued at once. 333 on 2026-09-24; the chain "
        "rollup now derives marker and value together from `latest`, so "
        "the count falls as each contract is next touched.",
    ),
    Assertion(
        "grain.canonical_quarantine_reaches_the_entity", GRAIN,
        "A quarantined canonical notice leaves its :Contract without a "
        "value", BLOCK, "cypher",
        "MATCH (x:Notice) WHERE x.value_quarantined = true "
        "AND x.is_current = true "
        "MATCH (x)-[:NOTICE_OF]->(e:Contract) "
        "WHERE coalesce(e.value_quarantined, false) = false "
        "OR e.value_eur IS NOT NULL "
        "RETURN count(*) AS violations",
        zero_violations("quarantines that did not reach the entity"),
        "The other direction, and the one that hid the bug: the loader "
        "withheld the value and the entity write cleared it, then the "
        "chain rollup — which takes 'the newest notice that still HAS a "
        "value' — reached PAST the quarantined notice to an older one and "
        "wrote that figure back. 630 on 2026-09-24. Distinct from "
        "values.quarantined_carries_no_value, which only sees an entity "
        "that kept BOTH the marker and a value.",
    ),
    Assertion(
        "values.company_vat_is_country_prefixed", VALUES,
        "No Company stores a bare national number as its VAT", BLOCK,
        "cypher",
        "MATCH (c:Company) WHERE c.vat IS NOT NULL RETURN "
        "count(*) AS total, "
        "count(CASE WHEN NOT c.vat =~ '^[A-Z]{2}.*' THEN 1 END) "
        "AS violations",
        zero_violations("bare national numbers stored as VAT", "total"),
        "C3's invariant. A bare PT NIF (503536717) is not a VAT and must "
        "never be stored as one: the matcher would compare it against "
        "another country's number of the same shape. The cleaning stage "
        "prefixes the organisation's country before identity is assigned "
        "and canon_vat's per-country regex refuses whatever is still not "
        "a VAT. Green on 2026-09-24 (0 of 67,641) — a guard, not a "
        "symptom.",
    ),
    Assertion(
        "values.supplier_withheld_rate_is_sane", VALUES,
        "Recent contracts withhold at most 1% of their suppliers", WARN,
        "cypher",
        "MATCH (c:Contract) WHERE c.source IS NULL AND c.publication_date >= "
        "toString(date() - duration({days: 7})) RETURN count(*) AS total, "
        "sum(CASE WHEN coalesce(c.suppliers_withheld_count, 0) > 0 "
        "THEN 1 ELSE 0 END) AS hits",
        max_ratio(0.01, "contracts with a withheld supplier"),
        "Withholding a supplier deletes it from its award and nothing "
        "downstream can recover the name, so a name rule that fires too "
        "widely is the worst thing the cleaning stage can do. "
        "generic.name_is_sentence did exactly that — 5.2% of every prod "
        "name over 80 characters, real institutions among them — and "
        "nothing noticed until the withheld list was read by hand. The "
        "named families sit at 1 in 12,128 (0.01%). This is the tripwire "
        "for the next rule that reaches too far.",
    ),
    # Contracts ingested by the cleaning-stage loader carry cleaning_rules
    # (an empty list when nothing fired). The graph has no ingest timestamp
    # to key on, so publication_date over the last 7 days is the proxy: the
    # daily incremental run ingests those; a backfill of older notices is
    # not covered. Stays red until the loader AND the neo4j sink that
    # persists the field are both deployed — WARN, not BLOCK.
    Assertion(
        "coverage.contract_cleaning_rules_present", COVERAGE,
        "TED contracts published in the last 7 days carry cleaning_rules (>=95%)",
        WARN, "cypher",
        "MATCH (c:Contract) WHERE c.publication_date >= "
        "toString(date() - duration({days: 7})) AND c.source IS NULL "
        "RETURN count(*) AS total, count(c.cleaning_rules) AS covered",
        min_coverage(0.95, "cleaning_rules"),
        "Every notice now passes through the cleaning stage, which stamps "
        "the rules that fired (or []) on the event. A recent contract "
        "without the field was written by a loader or sink that predates "
        "the stage, so its suppliers and value were never cleaned.",
    ),
    # ── InvestmentFund model (funds are not companies) ────────────────
    Assertion(
        "keys.investmentfund_gmr_id", KEYS,
        "Every InvestmentFund has a gmr_id", BLOCK,
        "cypher",
        "MATCH (f:InvestmentFund) WHERE f.gmr_id IS NULL "
        "RETURN count(f) AS violations",
        zero_violations(),
        "gmr_id is the merge key; a fund without one can never be "
        "updated or relabeled again.",
    ),
    Assertion(
        "refs.no_dual_company_fund_label", REFS,
        "No node is both :Company and :InvestmentFund", BLOCK,
        "cypher",
        "MATCH (n) WHERE n:Company AND n:InvestmentFund "
        "RETURN count(n) AS violations",
        zero_violations(),
        "The neo4j-sink relabels in place (SET :InvestmentFund REMOVE "
        ":Company, and UpsertCompany refreshes never relabel back). A "
        "dual-labeled node means that invariant broke and queries "
        "would double-count the entity on both surfaces.",
    ),
    # ── #270: GLEIF entity.category is the SOLE authority for the
    # Company/InvestmentFund label, and match provenance rides the
    # award edge. ────────────────────────────────────────────────────
    Assertion(
        "refs.company_not_gleif_fund", REFS,
        "No :Company is a GLEIF fund (entity_kind='FUND')", BLOCK,
        "cypher",
        "MATCH (c:Company) WHERE c.entity_kind = 'FUND' "
        "RETURN count(*) AS violations",
        zero_violations("companies GLEIF records as FUND but not relabeled"),
        "GLEIF entity.category drives the label. A Company GLEIF calls a "
        "FUND should have been relabeled :InvestmentFund in the same sink "
        "write; a residual here means the relabel/reprocess has not "
        "caught up.",
    ),
    Assertion(
        "refs.fund_matches_gleif_category", REFS,
        "Every :InvestmentFund GLEIF knows is category FUND", BLOCK,
        "cypher",
        "MATCH (f:InvestmentFund) WHERE f.entity_kind IS NOT NULL "
        "AND f.entity_kind <> 'FUND' RETURN count(*) AS violations",
        zero_violations("funds GLEIF records as a non-FUND category"),
        "The inverse guard and the #270 headline: asset managers "
        "(BNP Paribas AM, Ostrum AM) were promoted to :InvestmentFund "
        "from the securityType of instruments they ISSUE, though GLEIF "
        "records them GENERAL. entity.category, not FIGI, decides; the "
        "sink reverts them to :Company on the next GLEIF reprocess.",
    ),
    Assertion(
        "coverage.graph_stub_nodes", COVERAGE,
        "Stub placeholder nodes stay near zero", WARN, "cypher",
        "MATCH (n) WHERE n._stub RETURN count(n) AS stubs",
        le_threshold("stubs", 100, "stub placeholder nodes"),
        "The neo4j sink MERGEs a {_stub: true} placeholder when a "
        "relationship's endpoint hasn't arrived yet (instead of silently "
        "dropping the edge); the entity's own upsert clears the flag. A "
        "persistent stub population means a source is referencing "
        "entities nothing ever loads — visible debt, not silent loss.",
    ),
    Assertion(
        "coverage.fund_label_sourced", COVERAGE,
        "InvestmentFund labels are GLEIF-sourced (entity_kind='FUND')",
        WARN, "cypher",
        "MATCH (f:InvestmentFund) RETURN count(f) AS total, "
        "count(CASE WHEN f.entity_kind = 'FUND' THEN 1 END) AS covered",
        min_coverage(0.90, "GLEIF-sourced fund labels"),
        "Surfaces :InvestmentFund nodes with no GLEIF FUND category "
        "backing — historical instrument-inferred labels with no LEI in "
        "GLEIF to confirm them. WARN not BLOCK: there is no authority to "
        "revert them against, so they are cleaned up out-of-band rather "
        "than gated on.",
    ),
    Assertion(
        "values.awarded_to_match_confidence_range", VALUES,
        "AWARDED_TO.match_confidence is within [0,1]", BLOCK, "cypher",
        "MATCH ()-[r:AWARDED_TO]->() WHERE r.match_confidence IS NOT NULL "
        "AND (r.match_confidence < 0 OR r.match_confidence > 1) "
        "RETURN count(*) AS violations",
        zero_violations("out-of-range match_confidence values"),
        "Match provenance on the award edge must be sane: a confidence "
        "outside [0,1] is a producer bug, not a real attribution.",
    ),
    Assertion(
        "values.awarded_to_match_tier_known", VALUES,
        "AWARDED_TO.match_tier is a known tier", BLOCK, "cypher",
        "MATCH ()-[r:AWARDED_TO]->() WHERE r.match_tier IS NOT NULL "
        "AND NOT r.match_tier IN "
        "['lei', 'vat', 'cik', 'registered_as', 'name_country', 'fuzzy'] "
        "RETURN count(*) AS violations",
        zero_violations("unknown match_tier values"),
        "The edge tier separates exact (lei/vat/cik) from name-based "
        "(name_country/fuzzy) attributions; an unknown value would break "
        "that read in queries and the UI.",
    ),
    # ── parties[] fan-out (multi-supplier TED notices, schemas 0.2.0) ──
    # The loader resolves EVERY named supplier and the sink fans the list
    # out to AWARDED_TO (winners) / BID_ON (named losing bidders) edges.
    Assertion(
        "values.bid_on_match_confidence_range", VALUES,
        "BID_ON.match_confidence is within [0,1]", BLOCK, "cypher",
        "MATCH ()-[r:BID_ON]->() WHERE r.match_confidence IS NOT NULL "
        "AND (r.match_confidence < 0 OR r.match_confidence > 1) "
        "RETURN count(*) AS violations",
        zero_violations("out-of-range match_confidence values"),
        "Named-tenderer (losing bidder) edges carry the same consolidator "
        "provenance the AWARDED_TO edge does; a confidence outside [0,1] "
        "is a producer bug, not a real attribution.",
    ),
    Assertion(
        "coverage.hu_eforms_bidder_edges", COVERAGE,
        "eForms-era Hungarian contracts carry named-bidder BID_ON edges",
        WARN, "cypher",
        "MATCH (c:Contract) WHERE c.country IN ['HUN', 'HU'] "
        "AND c.publication_date >= '2023-01-01' "
        "WITH count(c) AS total "
        "OPTIONAL MATCH (hc:Contract)<-[b:BID_ON]-(:Company) "
        "WHERE hc.country IN ['HUN', 'HU'] "
        "AND hc.publication_date >= '2023-01-01' "
        "WITH total, count(b) AS bid_edges "
        "RETURN total, CASE WHEN total >= 1000 AND bid_edges = 0 "
        "THEN 1 ELSE 0 END AS violations",
        zero_violations("HU eForms cohorts with zero named-bidder edges",
                        "total"),
        "Hungarian EKR (like Swedish eSenders) attaches ALL received "
        "tenders to eForms award notices, so once the parties[] re-"
        "ingestion has run, a HU eForms-era cohort in the thousands with "
        "not one BID_ON edge means the named-supplier fan-out is broken "
        "(producer parties[] or sink edge render). WARN, not BLOCK: the "
        "signal only exists after contracts re-ingest with eforms-parser "
        ">=0.8.0 + schemas >=0.2.0, and losing-bidder disclosure is "
        "per-country practice, not an EU-wide guarantee.",
    ),
    Assertion(
        "coverage.fund_unit_security_type", COVERAGE,
        "Fund unit listings carry security_type", WARN,
        "cypher",
        "MATCH (:InvestmentFund)-[:LISTED_AS]->(l:Listing) "
        "RETURN sum(CASE WHEN l.security_type IS NULL THEN 1 ELSE 0 "
        "END) AS violations, count(l) AS total",
        zero_violations(total_key="total"),
        "Fund units are only routed at the fund BECAUSE of "
        "security_type; a unit without it was attached by some other "
        "path and deserves a look.",
    ),
    # ── Price layer (NFS index vs graph universe) ─────────────────────
    Assertion(
        "freshness.price_index_present", FRESHNESS,
        "Price index + graph universe exist on the NFS", WARN,
        "prices",
        "index_present,universe_present",
        lambda row: (
            bool(row.get("index_present")) and bool(row.get("universe_present")),
            f"index_present={row.get('index_present')} "
            f"universe_present={row.get('universe_present')}",
        ),
        "Both files are produced nightly (etl-price-universe 02:30, "
        "usa-stock-price-fetcher 03:00). Either missing means the "
        "price pipeline is stranded again — exactly the 2026-03..07 "
        "outage this cron chain fixed.",
    ),
    Assertion(
        "freshness.price_data_fresh", FRESHNESS,
        "Tracked tickers are mostly fresh (7d)", WARN,
        "prices",
        "fresh_ratio",
        lambda row: (
            float(row.get("fresh_ratio") or 0) >= 0.5,
            f"fresh_ratio={row.get('fresh_ratio')} "
            f"(fresh={row.get('fresh_7d')}/with_data={row.get('with_data')})",
        ),
        "Yahoo throttling or a dead cron shows up here first. 0.5 is "
        "deliberately loose while the initial multi-night backlog "
        "clears; tighten once universe_backlog approaches zero.",
    ),
    # ── Petitions + legislative spine (petitions plan P0-P2) ──────────
    Assertion(
        "keys.petition_unique", KEYS,
        "Petitions are unique per (system, petition_id)", BLOCK, "cypher",
        "MATCH (p:Petition) WITH p.system AS s, p.petition_id AS id, "
        "count(*) AS c WHERE c > 1 RETURN count(*) AS violations",
        zero_violations("duplicate petition keys"),
        "The sink MERGEs petitions on (system, petition_id). A duplicate "
        "means the composite key regressed and every daily re-sync would "
        "fork the register into parallel node sets.",
    ),
    Assertion(
        "coverage.petitions_present", COVERAGE,
        "The ECI register is loaded (>=100 petitions)", WARN, "cypher",
        "MATCH (p:Petition {system: 'eu-eci'}) RETURN count(p) AS found",
        at_least("found", 100, "eu-eci petitions"),
        "The register holds 132 initiatives (2026-07); the daily sync "
        "re-emits all of them. A count under 100 means the sync died or "
        "the offset-pagination bug (150 raw -> 52 unique, fixed "
        "2026-07-14) came back in another shape.",
    ),
    Assertion(
        "coverage.petitions_answered_dated", COVERAGE,
        "ANSWERED petitions carry an answered_date", WARN, "cypher",
        "MATCH (p:Petition {status: 'ANSWERED'}) "
        "WHERE p.answered_date IS NULL RETURN count(*) AS violations",
        zero_violations("answered petitions without a date"),
        "The answer date comes from the register's progress timeline; its "
        "absence on an ANSWERED initiative means the milestone parse "
        "regressed — and the petitions funnel story needs that date.",
    ),
    Assertion(
        "freshness.petition_snapshots_daily", FRESHNESS,
        "Supporter snapshots landed within the last 2 days", WARN, "sql",
        "SELECT count(*) AS found FROM events.petition_supporters "
        "WHERE snapshot_date >= current_date - 1",
        at_least("found", 100, "recent supporter snapshots"),
        "The daily ECI sync writes one snapshot row per initiative into "
        "events.petition_supporters — the time series behind petition "
        "momentum charts. Missing rows mean the 05:10 cron failed and the "
        "series has a hole it can never backfill (supporter counts are "
        "only observable live).",
    ),
    Assertion(
        "consistency.legal_act_spine", CONSISTENCY,
        "The :LegalAct spine tracks the mirror's sector-3 corpus", WARN,
        "consistency", "LegislativeSpine",
        zero_violations("spine shortfall beyond 5% (or excess)"),
        "The materializer sweeps the mirror daily (05:45, after the 04:30 "
        "delta). During the prod 1949->2026 backfill the mirror grows "
        "daily and the spine follows next morning — hence the 5% "
        "tolerance. Excess is never tolerated: acts in the graph that the "
        "mirror doesn't have means the spine outlived a mirror wipe.",
    ),
    Assertion(
        "coverage.legal_act_titles", COVERAGE,
        "Materialized legal acts carry a title (EN or FR)", WARN, "cypher",
        "MATCH (a:LegalAct) WHERE a.source = 'cellar-mirror' "
        "AND a.doc_type IN ['Directive', 'Regulation', 'Decision'] "
        "WITH count(a) AS total, "
        "count(CASE WHEN a.title_en IS NOT NULL OR a.title_fr IS NOT NULL "
        "THEN 1 END) AS covered RETURN total, covered",
        min_coverage(0.75, "titled L/R/D legal acts"),
        "A :LegalAct without any title renders as a bare CELEX on petition "
        "pages and in future story links. Scoped to Directives/Regulations/"
        "Decisions. Floor is data-informed: prod (deep history) measures "
        "99%, the shared 2023+ slice only 77% — recent acts' translations "
        "lag in CELLAR, so 75% accommodates both without permanent noise.",
    ),
    Assertion(
        "refs.petition_edges_provenance", REFS,
        "Petition->legislation edges carry provenance", BLOCK, "cypher",
        "MATCH (:Petition)-[r:REGISTERED_BY|ANSWERED_BY|LED_TO]->(:LegalAct) "
        "WHERE r.provenance IS NULL RETURN count(*) AS violations",
        zero_violations("edges without provenance"),
        "Every petition->legislation edge is written by the materializer "
        "with provenance='eci-register' and the match method. An edge "
        "without provenance was written by something else — that path "
        "must not exist.",
    ),
    Assertion(
        "coverage.petitions_answered_linked", COVERAGE,
        "Answered petitions link to their answer communication", WARN,
        "cypher",
        "MATCH (:Petition)-[r:ANSWERED_BY]->(:LegalAct) "
        "RETURN count(r) AS found",
        at_least("found", 1, "ANSWERED_BY edges"),
        "The three-tier answer linker (ref-exact via cdm:work_id_document, "
        "then gated title matching inside the answer-communication class) "
        "must produce edges wherever the mirror holds the communication — "
        "11 of 14 answered ECIs on prod as of 2026-07-24; the other three "
        "(2015-2021 C-series answers) were never published to CELLAR. Zero "
        "edges means the linker or its candidate query regressed.",
    ),
    Assertion(
        "refs.petition_answer_match_method", REFS,
        "ANSWERED_BY edges carry a known match method", BLOCK, "cypher",
        "MATCH (:Petition)-[r:ANSWERED_BY]->(:LegalAct) "
        "WHERE NOT r.matched IN ['ref-exact', 'title-substring', "
        "'title-tokens'] RETURN count(*) AS violations",
        zero_violations("edges with unknown match method"),
        "Every answer link records which tier produced it (and its "
        "register/mirror date delta) so any single link can be audited. "
        "An edge outside the known tiers was not written by the gated "
        "linker.",
    ),
    Assertion(
        "coverage.ted_bidder_disclosure_rate", COVERAGE,
        "Recent contracts mostly carry a bidder count", WARN, "cypher",
        "MATCH (c:Contract {is_current: true}) "
        "WHERE c.source IS NULL AND c.publication_date >= '2025' "
        "RETURN count(*) AS total, count(c.tenders_received) AS covered",
        min_coverage(0.75, "recent contracts with a bidder count"),
        "Guards the 2026-07-26 t-esubm fix. The extractor accepted only "
        "statistics code 'tenders' while many notices publish only "
        "'t-esubm' (electronic submissions); the count was dropped on the "
        "floor and the missing rate sat at 38-55% for two years, wearing "
        "a plausible disguise ('the record went dark after eForms'). "
        "Post-fix the rate is ~8%. If this climbs back above 25% the "
        "extractor has regressed or a new statistics code has appeared "
        "upstream — check the raw notice XML before believing any "
        "story about publication behaviour.",
    ),
    Assertion(
        "coverage.sanctioned_persons_present", COVERAGE,
        "Sanctioned persons are ingested, not filtered out", WARN, "cypher",
        "MATCH (s:SanctionedEntity) WHERE s.subject_type = 'person' "
        "RETURN count(s) AS found",
        at_least("found", 1000, "sanctioned persons"),
        "Persons were silently excluded from the sanctions feed until "
        "2026-07-19 (backlog item 11); 4,422 are now present. A drop to "
        "zero means the person path was filtered out again — the failure "
        "is invisible in every entity-count panel because companies keep "
        "flowing.",
    ),
    Assertion(
        "freshness.no_zombie_etl_runs", FRESHNESS,
        "No ETL run stuck in 'running'", WARN, "sql",
        "SELECT count(*) AS violations FROM events.etl_run "
        "WHERE status = 'running' AND started_at < now() - interval '1 day'",
        zero_violations("runs stuck in 'running'"),
        "A crashed job (OOM, SIGKILL, deadline) leaves its row at "
        "'running' forever, and with concurrencyPolicy=Forbid that blocks "
        "every later run of the same cron silently. 98 such rows had "
        "accumulated by 2026-07-05 (backlog item 22); zero on 07-27. "
        "This is the guard that turns a silent stall into a visible one.",
    ),
    Assertion(
        "consistency.cellar_ft_searchable", CONSISTENCY,
        "The mirror's full-text index is built and searchable", WARN,
        "consistency", "CellarFtIndex",
        zero_violations("ft canary misses"),
        "bif:contains on a term guaranteed present in legal titles must "
        "match. Zero matches = the VTLOG batch backlog is unprocessed — "
        "the exact silent state that left legislation search empty even "
        "though the index rule existed (found 2026-07-13: 15.2M rows "
        "pending on shared, 1.2B on prod). This assertion is the 'is the "
        "index actually done' signal during and after backfills.",
    ),
    # ── Names copied from Virtuoso for the search ─────────────────────
    # src/etl/mirror_names.py writes them, src/data_quality/mirrored_names.py
    # says what can go wrong. One of each for acts and for Wikidata items.
    *(Assertion(
        f"coverage.{what}_names_read", COVERAGE,
        f"The names of nearly every {noun} were copied from Virtuoso", WARN, "cypher",
        f"MATCH (n:{label}) RETURN count(n) AS total, count(n.names_read_at) AS covered",
        min_coverage(0.98, f"{noun}s whose names were read"),
        "Search finds them by these names. etl-mirror-names reads 20,000 new nodes a day; "
        "more than 2% waiting means it stopped, or a load outran it.",
    ) for what, noun, label in _MIRRORED),
    *(Assertion(
        f"coverage.{what}_names_present", COVERAGE,
        f"Nearly every {noun} that was read has a name", WARN, "cypher",
        f"MATCH (n:{label}) WHERE n.names_read_at IS NOT NULL RETURN count(n) AS total, "
        "count(CASE WHEN any(k IN keys(n) WHERE k STARTS WITH "
        f"'{prefix}_' AND n[k] IS NOT NULL) THEN 1 END) AS covered",
        min_coverage(floor, f"{noun}s with a name"),
        "A node without one cannot be found by it, and nothing else says so. On 2026-12-14 a "
        "quarter of the items had none: the loader did not ask for Wikidata's code for \"the "
        "same in every language\".",
    ) for (what, noun, label), prefix, floor in zip(_MIRRORED, ("title", "label"), (0.95, 0.97))),
    *(Assertion(
        f"coverage.{what}_names_recent", COVERAGE,
        f"No {noun}'s names were last read more than {MIRRORED_NAMES_MAX_DAYS} days ago",
        WARN, "cypher",
        f"MATCH (n:{label}) WHERE n.names_read_at < datetime() - "
        f"duration({{days: {MIRRORED_NAMES_MAX_DAYS}}}) RETURN count(n) AS violations",
        zero_violations(f"{noun}s with stale names"),
        "etl-mirror-names reads every node again after 120 days, so a corrected title or a "
        "renamed company arrives. Older than that plus a month means the rereading stopped.",
    ) for what, noun, label in _MIRRORED),
    Assertion(
        "consistency.act_names_match_mirror", CONSISTENCY,
        "Legal acts' titles are the mirror's, language by language (sampled)", WARN,
        "consistency", "MirroredActTitles",
        at_most_share(0.01, "act titles differ from the mirror"),
        "300 random acts, every language of each: a title missing here, one the mirror does not "
        "have, and one that differs all count. An act's title does not change, so more than 1% "
        "is the loader's doing.",
    ),
    Assertion(
        "consistency.item_names_match_mirror", CONSISTENCY,
        "Wikidata items' names are the mirror's, language by language (sampled)", WARN,
        "consistency", "MirroredItemNames",
        at_most_share(0.05, "item names differ from the mirror"),
        "300 random items, as for the acts. Wikidata is edited all the time and an item is read "
        "again after 120 days, so some differ; more than 5% is not editing.",
    ),
    Assertion(
        "consistency.search_indexes", CONSISTENCY,
        "Every full-text index the search reads exists, is online and complete", WARN,
        "consistency", "SearchIndexes",
        zero_with_detail("search indexes wrong"),
        "The API creates them at startup and only logs a refusal. A kind whose index is missing "
        "is left out of every search and named in the answer's `partial`; one whose index lacks "
        "a language is found less, silently.",
    ),
    # ── Linguistics enrichment (translations + embeddings) ────────────
    # The name embedding is the consolidator's (authority_name_embedding,
    # a matching feature); name translations are fontem-translator's,
    # published as TranslateAuthorityName and written by the neo4j-sink.
    # These are WARN, not BLOCK: coverage metrics, not deploy gates.
    Assertion(
        "linguistics.authority_embedding_coverage", LINGUISTICS,
        "Authorities carry a 768-d name_embedding", WARN, "cypher",
        "MATCH (a:Authority) RETURN count(a) AS total, "
        "count(CASE WHEN a.name_embedding IS NOT NULL "
        "AND a.name_embedding_dim = 768 THEN 1 END) AS covered",
        min_coverage(0.90, "authorities with a 768-d name_embedding"),
        "The consolidator's embedding_cosine_authority dedup rule only "
        "considers authorities whose name_embedding is 768-d (LaBSE) "
        "AND whose encoder is on its allowlist — a vector of any other "
        "shape is dead weight. The consolidator's authority_name_embedding "
        "rule writes it. WARN severity on purpose — a coverage metric, "
        "not a gate.",
    ),
    Assertion(
        "linguistics.authority_translation_coverage", LINGUISTICS,
        "Authorities carry >=20 of 24 EU-language names", WARN, "cypher",
        "MATCH (a:Authority) RETURN count(a) AS total, "
        "count(CASE WHEN size([p IN " + _NAME_LANG_LIST_CYPHER + " "
        "WHERE p IS NOT NULL]) >= 20 THEN 1 END) AS covered",
        min_coverage(0.90, "authorities with >=20 EU-language names"),
        "fontem-translator translates authority names as they appear in "
        "the event log and publishes TranslateAuthorityName; the neo4j-sink "
        "writes name_<lang> for the 24 EU official languages. The source "
        "language is never translated to itself, so 23 is the natural-full "
        "count; >=20 tolerates a few per-language failures without hiding a "
        "broken pipeline. WARN drives coverage rather than gating deploys.",
    ),
    # ── Consolidator resolution (live service probes) ─────────────────
    # BLOCK: these test /resolve correctness, not data coverage — they
    # only fail if resolution itself breaks. Every expectation below was
    # verified against prod on 2026-07-18; /resolve is read-only.
    Assertion(
        "resolution.known_company_resolves", RESOLUTION,
        "A known company resolves confidently", BLOCK, "consolidator",
        _resolve_spec(entity_type="Company", name="STRABAG AG",
                      country="AUT"),
        resolves_confidently(0.9, "STRABAG AG (AUT)"),
        "STRABAG AG/AUT currently resolves ambiguous with two "
        "name_country candidates at 0.95 (a known duplicate pair). The "
        "evaluator accepts either a direct match or >=1 candidate at "
        ">=0.9, so it passes in today's ambiguous state and keeps "
        "passing once the duplicate is merged. Failing means the "
        "name_country tier (name_clean index or country guard) broke.",
    ),
    Assertion(
        "resolution.nonsense_name_no_pair", RESOLUTION,
        "A nonsense name does not pair", BLOCK, "consolidator",
        _resolve_spec(entity_type="Company",
                      name="Zzqx Vylonter Quantum Bakery 9931 Kft.",
                      country="HUN"),
        no_confident_pair(0.9, "nonsense name (HUN)"),
        "A fabricated name must never produce a confident pairing — a "
        "match here means the fuzzy tier lost its guardrails and the "
        "consolidator would start merging strangers. Verified live: "
        "hint=no_match with zero candidates.",
    ),
    Assertion(
        "resolution.vat_exact_wins", RESOLUTION,
        "A hard VAT id resolves directly via the vat tier", BLOCK,
        "consolidator",
        _resolve_spec(entity_type="Company", vat="ATU13722300"),
        resolves_via_tier("vat", 0.99, "VAT ATU13722300"),
        "VAT is a tier-2 hard identifier: resolver.py assigns it "
        "confidence 0.99 (not 1.0 — that is reserved for LEI), verified "
        "live: ATU13722300 -> matched, tier=vat, confidence=0.99 (Pink "
        "Aviation Services, AUT). An ambiguous or name-tier answer for "
        "a hard ID means canonicalisation or the vat lookup regressed.",
    ),
    Assertion(
        "resolution.known_authority_resolves", RESOLUTION,
        "A known authority resolves confidently", BLOCK, "consolidator",
        _resolve_spec(entity_type="Authority", name="Ministerstvo vnitra",
                      country="CZE"),
        resolves_confidently(0.9, "Ministerstvo vnitra (CZE)"),
        "The Czech Ministry of the Interior is a country-level ministry "
        "with 2,142 awarded contracts — a stable, high-degree anchor. "
        "Verified live: matched via name_country at 0.95. Failure means "
        "authority resolution (name_clean/apoc.text.clean agreement or "
        "the country guard) broke for the most ordinary case there is.",
    ),

    # ---- TED bidder-count (tenders_received) anomaly trackers -------------
    # The parser reads the received-tenders total from a LotResult's
    # ReceivedSubmissionsStatistics. Two failure modes have bitten it:
    # a source/parse error injecting an impossible count (a 2026-03 award
    # showed 2,416,436 "bidders"), and notices publishing only the
    # "t-esubm" electronic-submission code going uncounted (fixed in
    # eforms 0.9.1). These WARN monitors surface both without hard-gating.
    Assertion(
        "coverage.bidder_count_within_sane_bound", COVERAGE,
        "No contract reports an impossible bidder count (>10000)",
        WARN, "cypher",
        "MATCH (c:Contract) WHERE c.tenders_received > 10000 "
        "RETURN count(*) AS violations, "
        "toString(max(c.tenders_received)) AS detail",
        zero_with_detail("contracts with an impossible bidder count"),
        "No real EU procurement draws more than a few dozen tenders; a "
        "count in the thousands+ is a parse/source error reading the wrong "
        "ReceivedSubmissionsStatistics value as the bidder total (seen: "
        "2,416,436). Non-zero => garbage counts are corrupting single-bidder "
        "indicators and any average-competition analysis.",
    ),
    Assertion(
        "coverage.bidder_count_not_placeholder", COVERAGE,
        "No contract carries the 999 / 9,999 placeholder as its bidder count",
        WARN, "cypher",
        "MATCH (c:Contract) USING INDEX c:Contract(tenders_received) "
        "WHERE c.tenders_received IN [999, 9999] RETURN count(*) AS violations",
        zero_violations("contracts with a placeholder bidder count"),
        "999 is a filler for 'many' or 'not counted', not a count: 1,498 notices carry it "
        "against 2 on 998 (prod, 2026-10-01). The cleaning stage withholds it "
        "(generic.bidder_count_placeholder); non-zero means notices loaded before that rule "
        "or a path around the stage, and every average of competition is inflated by it.",
    ),
    Assertion(
        "coverage.bidder_mean_not_outlier_inflated", COVERAGE,
        "No month's mean bidder count in TED is >3x its median (outlier-inflated)",
        WARN, "cypher",
        # TED only: DECP counts everyone admitted to a purchasing system on
        # each contract under it (819 on 1,332 of France Télévisions').
        "MATCH (c:Contract) "
        "WHERE c.publication_date >= '2024-01-01' AND c.source IS NULL "
        "  AND c.tenders_received IS NOT NULL AND c.tenders_received > 0 "
        "WITH substring(c.publication_date,0,7) AS mon, "
        "     avg(toFloat(c.tenders_received)) AS mavg, "
        "     percentileCont(toFloat(c.tenders_received),0.5) AS mmed, "
        "     count(*) AS n "
        "WHERE n >= 500 AND mmed > 0 AND mavg > 3*mmed "
        "WITH collect(mon) AS bad "
        "RETURN size(bad) AS violations, "
        "       reduce(s='', m IN bad | s + m + ' ') AS detail",
        zero_with_detail("months whose mean bidder count is outlier-inflated"),
        "A month whose average bidder count sits far above its median is "
        "contaminated by impossible outliers (the parser mis-read a value) "
        "or a sudden distribution break — the exact signature of the bidder "
        "regression, whose symptom was the fleet-wide average lurching after "
        "a point in time. Robust to normal month-to-month noise (median-"
        "anchored). Lists the offending months.",
    ),

    # ---- TED value-scale + NUTS enrichment trackers ----------------------
    # Guard + progress meters for the 2026-07 milli-euro (x1000) leak fix
    # and the place-of-performance NUTS backfill. See scale_normalization
    # and the ted-milli-euro-leak investigation.
    Assertion(
        "values.no_scale_stale_current_value", VALUES,
        "No Contract's total-value copy is a x1000-stale derived field",
        BLOCK, "cypher",
        "MATCH (c:Contract) "
        "WHERE c.value_eur IS NOT NULL AND c.current_value IS NOT NULL "
        "  AND c.value_eur > 0 "
        "  AND c.current_value / c.value_eur > 900 "
        "  AND c.current_value / c.value_eur < 1100 "
        "RETURN count(*) AS violations, "
        "  toString(collect(c.ted_notice_id)[0]) AS detail",
        zero_with_detail("contracts whose current_value is x1000 its value_eur"),
        "trusted_value_sum aggregates coalesce(current_value, value_eur). A "
        "current_value stuck at ~1000x value_eur means a scale correction "
        "updated value_eur but not the derived current_value, so totals still "
        "read x1000 even though the contract row looks fixed. This is exactly "
        "the split that made a EUR 9.28M school total EUR 9.28B.",
    ),
    Assertion(
        "values.no_implausible_trusted_pt_contract", VALUES,
        "No trusted Portuguese contract exceeds EUR 1B", BLOCK, "cypher",
        "MATCH (c:Contract) WHERE c.country = 'PRT' "
        "  AND c.source IS NULL AND c.register_current_value IS NULL "
        "  AND coalesce(c.is_current, (c.notice_type IS NULL "
        "      OR c.notice_type <> 'can-modif')) "
        "  AND NOT coalesce(c.value_low_confidence, false) "
        "  AND coalesce(c.current_value, c.value_eur, 0) > 1000000000 "
        "RETURN count(*) AS violations, "
        "  toString(collect(c.ted_notice_id)[0]) AS detail",
        zero_with_detail("trusted PT contracts over EUR 1B"),
        "Portugal's entire annual public procurement is ~EUR 10-15B, so no "
        "single trusted PT contract reaches EUR 1B — a survivor is an "
        "uncorrected milli-euro (x1000) leak the scale normaliser missed. "
        "PT-scoped on purpose: an absolute bar catches real framework "
        "ceilings in larger member states (SWE/GBR/FIN), which are not this "
        "bug. See the ted-milli-euro-leak investigation. TED's own figures "
        "only: the leak is TED's scale, and where Portugal's register (BASE) "
        "states the price, totals read the register's, in euros as published "
        "(the Porto (Campanhã)-Oiã high-speed rail concession, base-pt:11724697, "
        "is a real EUR 1.66B).",
    ),
    Assertion(
        "values.register_price_matches_covering", VALUES,
        "A covered contract carries its register contracts' summed price",
        BLOCK, "cypher",
        "MATCH (s:Contract)-[:COVERED_BY]->(t:Contract) "
        # The sink's own rule (register_values.RESTATE): a doubtful price is
        # not carried over, and France's only where TED has none it trusts.
        "WITH t, NOT coalesce(s.value_low_confidence, false) "
        "  AND (coalesce(s.source, '') <> 'decp-fr' OR t.value_eur IS NULL "
        "       OR coalesce(t.value_low_confidence, false)) AS used, s "
        "WITH t, CASE WHEN used THEN s.value_eur END AS v, "
        "  CASE WHEN used THEN coalesce(s.current_value, s.value_eur) END AS c "
        "WITH t, CASE WHEN count(v) > 0 THEN sum(v) END AS signed, "
        "  CASE WHEN count(c) > 0 THEN sum(c) END AS latest "
        "WHERE (signed IS NULL) <> (t.register_value_eur IS NULL) "
        "   OR abs(t.register_value_eur - signed) > 0.01 "
        "   OR (latest IS NULL) <> (t.register_current_value IS NULL) "
        "   OR abs(t.register_current_value - latest) > 0.01 "
        "RETURN count(*) AS violations, "
        "  toString(collect(t.contract_key)[0]) AS detail",
        zero_with_detail("covered contracts whose register price is stale"),
        "Lists and totals show the register's price for a contract it covers "
        "(_value_quality, point 4), read from register_value_eur / "
        "register_current_value, which the neo4j sink restates when a "
        "COVERED_BY is written or a covering contract is re-published. A "
        "mismatch means a list shows a price the register no longer states; "
        "python -m neo4j_sink.register_values --apply restates them.",
    ),
    Assertion(
        "coverage.contract_nuts_2026", COVERAGE,
        "2026 contracts carry a NUTS place-of-performance (>=60%)",
        WARN, "cypher",
        "MATCH (c:Contract) WHERE c.publication_date >= '2026-01-01' "
        "RETURN count(*) AS total, count(c.nuts) AS covered",
        min_coverage(0.60, "contract NUTS"),
        "eForms carries the place-of-performance NUTS on almost every "
        "notice (RealizedLocation/CountrySubentityCode). Low coverage means "
        "the parser+loader nuts path or the historical reprocess has not "
        "populated it yet — the class of gap that left NUTS filtering blind "
        "to every contract before 2026-07.",
    ),
    # ---- Goods trade (Eurostat Comext, load_eu_trade) ----------------------
    # ~2.6M :TradeFlow nodes a year, so nothing here scans the label: counts
    # come from the count store and value checks seek the product index.
    Assertion(
        "refs.trade_flow_has_its_three_edges", REFS,
        "Every :TradeFlow links its reporter, partner and product", BLOCK, "cypher",
        "CALL () { MATCH (f:TradeFlow) RETURN count(f) AS total } "
        "CALL () { MATCH (:TradeFlow)-[r:REPORTED_BY]->() RETURN count(r) AS rep } "
        "CALL () { MATCH (:TradeFlow)-[r:WITH_PARTNER]->() RETURN count(r) AS par } "
        "CALL () { MATCH (:TradeFlow)-[r:OF_PRODUCT]->() RETURN count(r) AS prod } "
        "RETURN total, abs(total - rep) + abs(total - par) + abs(total - prod) "
        "AS violations",
        zero_violations("missing or surplus trade-flow edges", "total"),
        "A flow without its Country or HsCode edge is invisible to every query "
        "that starts from a country or a product; the edge MATCH resolves "
        "targets by `code`, and a key-field regression drops them silently.",
    ),
    Assertion(
        "refs.trade_endpoints_are_not_stubs", REFS,
        "No :Country or :HsCode is an edge-created stub", BLOCK, "cypher",
        "CALL () { MATCH (c:Country) WHERE c._stub RETURN count(c) AS a } "
        "CALL () { MATCH (h:HsCode) WHERE h._stub RETURN count(h) AS b } "
        "RETURN a + b AS violations",
        zero_violations("stub countries or headings"),
        "The loader emits every Country and HsCode ahead of the flows. A stub "
        "means a flow arrived first, and the stub (keyed by code alone) will "
        "never merge with the taxonomy node: the country exists twice.",
    ),
    Assertion(
        "values.trade_flow_months_add_up", VALUES,
        "Fuel trade flows: 12 non-negative months summing to the year", BLOCK,
        "cypher",
        "MATCH (f:TradeFlow) WHERE f.product IN ['2709', '2710', '2711'] "
        "RETURN count(*) AS total, count(CASE WHEN "
        "  size(f.monthly_value_eur) <> 12 OR size(f.monthly_quantity_kg) <> 12 "
        "  OR any(v IN f.monthly_value_eur WHERE v < 0) "
        "  OR abs(reduce(s = 0.0, v IN f.monthly_value_eur | s + v) - f.value_eur) > 1 "
        "  OR reduce(s = 0, q IN f.monthly_quantity_kg | s + q) <> f.quantity_kg "
        "THEN 1 END) AS violations",
        zero_violations("fuel flows whose months do not make the year", "total"),
        "The builder derives the year from the months, so a mismatch means "
        "something wrote the node outside that path. Checked on the fuel "
        "headings (index seek, ~40k nodes) rather than all ~15M.",
    ),
    Assertion(
        "values.trade_reporters_are_eu", VALUES,
        "Only EU member states, and the UK until 2020, report trade flows",
        BLOCK, "cypher",
        "MATCH (c:Country) WHERE EXISTS { (c)<-[:REPORTED_BY]-(:TradeFlow) } "
        "AND NOT c.code IN ['AUT','BEL','BGR','CYP','CZE','DEU','DNK','EST',"
        "'ESP','FIN','FRA','GRC','HRV','HUN','IRL','ITA','LTU','LUX','LVA',"
        "'MLT','NLD','POL','PRT','ROU','SWE','SVN','SVK','GBR'] "
        "RETURN count(c) AS violations, toString(collect(c.code)[0]) AS detail",
        zero_with_detail("non-EU reporters"),
        "Comext's reporters are the member states of each year; the history "
        "from 1988 includes the UK until it left. Another reporter means the "
        "partner and reporter columns were swapped.",
    ),
    Assertion(
        "golden.trade_hungary_russian_crude_2023", GOLDEN,
        "Hungary imported >4 Mt of Russian crude oil in 2023", BLOCK, "cypher",
        "OPTIONAL MATCH (f:TradeFlow {flow_id: 'HUN-RUS-2709-import-2023'}) "
        "RETURN coalesce(f.quantity_kg, 0) / 1000000 AS found",
        at_least("found", 4000, "HU crude from RU 2023 kt"),
        "Comext states 4.73 Mt (pipeline crude via Druzhba, exempt from the "
        "EU embargo). A miss means the flow, the key or a year was dropped.",
    ),
    Assertion(
        "golden.trade_eu_russian_crude_2021", GOLDEN,
        "EU crude oil imports from Russia in 2021 total 100-130 Mt", BLOCK,
        "cypher",
        "MATCH (f:TradeFlow) WHERE f.product = '2709' AND f.partner = 'RUS' "
        "AND f.flow = 'import' AND f.year = 2021 "
        "RETURN coalesce(sum(f.quantity_kg), 0) / 1000000 AS crude_kt",
        in_band("crude_kt", 100_000, 130_000, "EU-27 crude from RU 2021 kt"),
        "Comext's EU-27 aggregate for 2021 is 114.4 Mt. Below the band is a "
        "dropped reporter; above it, a double count (e.g. TOTAL rows or two "
        "statistical procedures loaded twice).",
    ),
    Assertion(
        "coverage.trade_reaches_a_recent_month", COVERAGE,
        "Trade data reaches a month under 100 days old", WARN, "cypher",
        "OPTIONAL MATCH (w:TradeWatermark {id: 'comext-products'}) "
        "RETURN w.latest_period AS latest",
        month_within_days("latest", 100, "Comext"),
        "Eurostat publishes a month about seven weeks after it ends, so the "
        "newest month is normally 45-80 days old. Past 100, a release was "
        "missed — by Eurostat or by the loader.",
    ),

    # ---- Armed conflicts (UCDP/PRIO ACD, load_conflicts --source ucdp) ------
    # A few hundred nodes: full scans are cheap here.
    Assertion(
        "values.armed_conflict_lists_aligned", VALUES,
        "Each :ArmedConflict's per-year and per-episode lists line up", BLOCK,
        "cypher",
        "MATCH (c:ArmedConflict) RETURN count(c) AS total, count(CASE WHEN "
        "  size(c.intensity_levels) <> size(c.years) "
        "  OR size(c.conflict_types) <> size(c.years) "
        "  OR (c.side_b_names IS NOT NULL AND (size(c.side_b_names) <> size(c.years) "
        "      OR size(c.side_a_names) <> size(c.years))) "
        "  OR size(c.episode_ends) <> size(c.episode_starts) "
        "  OR size(c.episode_start_precisions) <> size(c.episode_starts) "
        "THEN 1 END) AS violations",
        zero_violations("conflicts with misaligned lists", "total"),
        "The events endpoint reads a year's intensity, type and parties, and an "
        "episode's end, by position. A list out of step dates or names an event "
        "wrongly without failing anywhere.",
    ),
    Assertion(
        "refs.armed_conflict_roles_within_its_years", REFS,
        "A government's years in a conflict are years of that conflict", BLOCK,
        "cypher",
        "MATCH (c:ArmedConflict)-[r:ON_SIDE_A|ON_SIDE_B|SUPPORTS_SIDE_A|SUPPORTS_SIDE_B]"
        "->(:Country) WHERE any(y IN r.years WHERE NOT y IN c.years) "
        "RETURN count(r) AS violations",
        zero_violations("role edges with years outside their conflict"),
        "Both come from the same UCDP rows. A role year the conflict lacks means "
        "a role edge survived from an older release that the newer one revised: "
        "the sink only MERGEs edges.",
    ),
    Assertion(
        "golden.ucdp_russia_ukraine_war", GOLDEN,
        "UCDP 13243: Russia and Ukraine are its primary sides, the episode from "
        "2022-02-24", BLOCK, "cypher",
        "OPTIONAL MATCH (c:ArmedConflict {conflict_id: 13243}) "
        "RETURN CASE WHEN c IS NOT NULL AND '2022-02-24' IN c.episode_starts "
        "AND EXISTS { (c)-[:ON_SIDE_A]->(:Country {code: 'RUS'}) } "
        "AND EXISTS { (c)-[:ON_SIDE_B]->(:Country {code: 'UKR'}) } "
        "THEN 1 ELSE 0 END AS found",
        at_least("found", 1, "Russia-Ukraine war as UCDP codes it"),
        "UCDP/PRIO ACD 26.1 codes the interstate conflict with Government of "
        "Russia (Soviet Union) on side A and Government of Ukraine on side B, its "
        "current episode starting 2022-02-24. A miss means a government stopped "
        "resolving to its country, or the episodes were lost.",
    ),
    Assertion(
        "golden.ucdp_russia_supported_south_ossetia_2008", GOLDEN,
        "UCDP 393: Russia is a secondary party on side B in 2008", BLOCK, "cypher",
        "OPTIONAL MATCH (c:ArmedConflict {conflict_id: 393})-[r:SUPPORTS_SIDE_B]->"
        "(:Country {code: 'RUS'}) RETURN count(r) AS found",
        at_least("found", 1, "Russia supporting South Ossetia, 2008"),
        "The supporting governments are what puts a war on a country that is "
        "not a primary party (Georgia v South Ossetia, 2008). A miss means the "
        "secondary sides stopped loading.",
    ),
    Assertion(
        "coverage.armed_conflicts_loaded", COVERAGE,
        "The UCDP release is loaded (>=290 conflicts)", WARN, "cypher",
        "MATCH (c:ArmedConflict) RETURN count(c) AS found",
        at_least("found", 290, "UCDP conflicts"),
        "Release 26.1 has 303 conflicts since 1946, and a release adds to the "
        "list; far fewer means a partial load.",
    ),
    Assertion(
        "coverage.ucdp_release_recent", COVERAGE,
        "UCDP's newest conflict year is at most two years back", WARN, "cypher",
        "MATCH (c:ArmedConflict) RETURN max(c.years[-1]) AS newest_year",
        year_within("newest_year", 2, "UCDP newest year"),
        "UCDP releases a year's data the June after it ends, so the newest year "
        "is one year back from June and two before it. Three means a release "
        "was missed, by UCDP or by the monthly job.",
    ),

    # ---- European Parliament plenary (load_eu_parliament) -------------------
    # Violation counts, so an environment that has not loaded it passes.
    Assertion(
        "values.parliament_vote_lists_match_counts", VALUES,
        "Each roll call names as many voters a side as its official count", BLOCK,
        "cypher",
        "MATCH (v:ParliamentVote) RETURN count(v) AS total, count(CASE WHEN "
        "  size(coalesce(v.voters_for, [])) <> v.votes_for "
        "  OR size(coalesce(v.voters_against, [])) <> v.votes_against "
        "  OR size(coalesce(v.voters_abstention, [])) <> v.votes_abstention "
        "THEN 1 END) AS violations",
        zero_violations("roll calls whose lists and counts differ", "total"),
        "The count and the names come from the same record. A difference would "
        "put a member on the wrong side of a vote, or leave them out of it.",
    ),
    Assertion(
        "refs.speech_speaker_known", REFS,
        "Every speech is linked to a politician the graph knows", BLOCK, "cypher",
        "MATCH (s:Speech) WHERE NOT EXISTS { (s)-[:SPOKEN_BY]->(p:Politician) "
        "WHERE p._stub IS NULL } AND s.speech_id <> 'MTG-PL-2022-02-14-OTH-11270000' "
        "RETURN count(s) AS violations",
        zero_violations("speeches without a known speaker"),
        "A sitting's people are emitted with its speeches. A placeholder here "
        "means someone the loader could not describe, and words with no name. "
        "One is known and left out: a speech of 14 February 2022 whose "
        "speaker neither the report nor the Parliament's API names.",
    ),
    Assertion(
        "golden.parliament_vaw_directive", GOLDEN,
        "Procedure 2022/0066(COD) links to directive 32024L1385", BLOCK, "cypher",
        "MATCH (p:LegislativeProcedure {process_id: '2022-0066'}) "
        "WHERE EXISTS { (:LegalAct {celex: '32024L1385'}) } AND NOT EXISTS { "
        "(p)-[:PRODUCED]->(:LegalAct {celex: '32024L1385'}) } "
        "RETURN count(p) AS violations",
        zero_violations("procedures missing the directive they produced"),
        "The directive on violence against women. A miss means the join from "
        "debates to the law broke: the dossier's number, or CELLAR's answer.",
    ),

    # ---- Territorial changes (COW Territorial Change v6, --source cow) -----
    Assertion(
        "coverage.territorial_changes_loaded", COVERAGE,
        "All 842 changes of COW Territorial Change v6 are loaded", WARN, "cypher",
        "MATCH (t:TerritorialChange) RETURN count(t) AS changes",
        in_band("changes", 842, 842, "COW v6 changes"),
        "The file is pinned by checksum and has 842 changes; any other count is "
        "a partial load, or a new version loaded without updating this.",
    ),
    Assertion(
        "golden.cow_crimea_2014", GOLDEN,
        "COW change 890: Russia gains Crimea from Ukraine, March 2014", BLOCK,
        "cypher",
        "OPTIONAL MATCH (t:TerritorialChange {change_id: 890}) "
        "RETURN CASE WHEN t IS NOT NULL AND t.year = 2014 AND t.month = 3 "
        "AND EXISTS { (t)-[:GAINED_BY]->(:Country {code: 'RUS'}) } "
        "AND EXISTS { (t)-[:LOST_BY]->(:Country {code: 'UKR'}) } "
        "THEN 1 ELSE 0 END AS found",
        at_least("found", 1, "COW 890"),
        "COW v6 records change 890 as 2014-03, gainer 365 (Russia), loser 369 "
        "(Ukraine). A miss means the COW-code crosswalk or the dates broke.",
    ),

    # ---- EU sanctions regimes (Sanctions Map + CELLAR, sanctions_regimes) ---
    Assertion(
        "coverage.sanctions_regimes_with_acts", COVERAGE,
        "At least 50 EU sanctions regimes have their basic acts", WARN, "cypher",
        "MATCH (r:SanctionsRegime) WHERE EXISTS { (r)-[:ESTABLISHED_BY]->() } "
        "RETURN count(r) AS found",
        at_least("found", 50, "regimes with basic acts"),
        "The Sanctions Map listed 55 regimes on 2026-10-29, 54 with an act in the "
        "mirror. Fewer means the map's links stopped resolving, or the mirror "
        "lost acts.",
    ),
    Assertion(
        "golden.sanctions_russia_regime", GOLDEN,
        "Russia's 2014 regime: founded by Regulation 833/2014, amended by "
        "2022/879", BLOCK, "cypher",
        "OPTIONAL MATCH (r:SanctionsRegime {regime_id: 26})-[:CONCERNS]->"
        "(:Country {code: 'RUS'}) "
        "RETURN CASE WHEN r IS NOT NULL "
        "AND EXISTS { (r)-[:ESTABLISHED_BY]->(:LegalAct {celex: '32014R0833'}) } "
        "AND EXISTS { (:LegalAct {celex: '32022R0879'})-[:AMENDS]->"
        "(:LegalAct {celex: '32014R0833'}) } THEN 1 ELSE 0 END AS found",
        at_least("found", 1, "Russia regime 26 and its 6th package"),
        "The Sanctions Map's regime 26 concerns Russia and links the consolidated "
        "Regulation 833/2014; CELLAR links Regulation 2022/879 to it as an "
        "amendment. A miss breaks every sanctions mark on Russia's page.",
    ),
    Assertion(
        "coverage.sanctions_regimes_read_recently", COVERAGE,
        "The sanctions regimes were read from the Sanctions Map in the last 3 days",
        WARN, "cypher",
        "MATCH (r:SanctionsRegime) RETURN max(r.retrieved) AS retrieved",
        date_within_days("retrieved", 3, "Sanctions Map read"),
        "The projection runs daily and stamps each regime with the day it read "
        "the map. Older means the job has stopped.",
    ),

    # ---- Country statistics: public finance and wealth -------------------
    # The stats store keys a country by its NUTS-0 code; the graph reaches
    # it through (:Country)-[:HAS_NUTS_REGION]->(:Nuts {code}). These hold
    # the two ends of that join and the values in between.
    Assertion(
        "refs.member_states_reach_nuts0", REFS,
        "Every member state's :Country links its NUTS-0 code",
        BLOCK, "cypher",
        f"UNWIND {_MEMBER_NUTS0_CYPHER} AS pair "
        "OPTIONAL MATCH (c:Country {code: pair[0]})-[:HAS_NUTS_REGION]->"
        "(n:Nuts {code: pair[1]}) "
        "WITH pair, n WHERE n IS NULL "
        "RETURN count(pair) AS violations, "
        "reduce(s = '', p IN collect(pair[0]) | s + p + ' ') AS detail",
        zero_with_detail("member states without their NUTS-0 link"),
        "Country statistics (WID, ECB, Eurostat, OECD, EU Tax Observatory) are "
        "stored under the NUTS-0 code; a country page and the assistant reach "
        "them from :Country through this edge. A missing one hides every "
        "statistic for that country.",
    ),
    Assertion(
        "stats.public_finance_on_nuts0", STATS,
        "OECD and EU Tax Observatory rows are keyed by a NUTS-0 country code",
        BLOCK, "stats",
        "SELECT count(DISTINCT o.geo_code) AS violations, "
        "coalesce(string_agg(DISTINCT o.geo_code, ', '), '') AS detail "
        "FROM fontem_stats.observation o "
        "WHERE o.dataset_code IN (SELECT code FROM fontem_stats.dataset "
        "                         WHERE source IN ('oecd', 'taxobs')) "
        "AND NOT EXISTS (SELECT 1 FROM fontem_stats.nuts_region n "
        "                WHERE n.level = 0 AND n.code = o.geo_code)",
        zero_with_detail("country codes off NUTS-0"),
        "These sources publish alpha-3 codes, which the loaders turn into the "
        "store's NUTS-0 code (Greece EL, Kosovo XK). A code outside NUTS-0 "
        "reaches no :Country and shows on no map.",
    ),
    Assertion(
        "stats.public_finance_values_in_range", STATS,
        "Tax revenue shares, effective rates and offshore amounts are in range",
        BLOCK, "stats",
        "SELECT count(*) AS violations, "
        "coalesce(string_agg(DISTINCT o.dataset_code || ':' || coalesce("
        "o.dimensions->>'unit_measure', o.dimensions->>'indicator'), ', '), '') "
        "AS detail "
        "FROM fontem_stats.observation o "
        "WHERE o.dataset_code IN ('oecd_tax_revenue', 'taxobs_effective_tax', "
        "'taxobs_profit_shifting', 'taxobs_offshore_wealth') "
        "AND NOT CASE "
        " WHEN o.dataset_code = 'oecd_tax_revenue' THEN "
        "  CASE o.dimensions->>'unit_measure' "
        "   WHEN 'PT_B1GQ' THEN o.value BETWEEN -1 AND 70 "
        "   WHEN 'PT_OTR_SECTOR' THEN o.value BETWEEN -1 AND 100.5 "
        "   ELSE true END "
        " WHEN o.dataset_code = 'taxobs_effective_tax' THEN "
        "  CASE WHEN o.dimensions->>'indicator' IN ('Total_tax_NDP', 'Labor_tax_rate') "
        "   THEN o.value BETWEEN 0 AND 1 ELSE o.value BETWEEN 0 AND 5 END "
        " WHEN o.dataset_code = 'taxobs_profit_shifting' THEN "
        "  CASE WHEN o.dimensions->>'indicator' IN ('corp_tax_lost', 'corp_tax_gain') "
        "   THEN o.value BETWEEN -0.1 AND 1 ELSE o.value BETWEEN -1 AND 1000 END "
        " ELSE o.value BETWEEN 0 AND 5000 "
        "END",
        zero_with_detail("values out of range"),
        "Catches a unit slip, not an outlier. The 2026-11 data peaks at 50% of "
        "GDP for total tax revenue, 0.66 for an effective labour tax rate, 0.76 "
        "for the share of corporate tax lost and USD 3,026 bn offshore. A "
        "percentage stored as a fraction (or millions as billions) lands "
        "outside these bounds. Capital and corporate rates can pass 1 on a "
        "small base (2.64 at most), so they get 5.",
    ),
    Assertion(
        "stats.public_finance_current", STATS,
        "Public-finance datasets hold a year within their publication lag",
        WARN, "stats",
        _public_finance_current_query(),
        zero_with_detail("datasets empty or behind"),
        "The newest year per dataset (dataset_stats.time_max) against "
        "PUBLIC_FINANCE_MAX_LAG_YEARS. Empty means never loaded; behind means "
        "a release came out and the sync did not take it, or the source "
        "stopped publishing.",
    ),

    # ---- Edges from keys entities carry (link_by_keys; 2026-12-19) -----------
    # Each counts only nodes whose key names a node the graph holds, so a code
    # outside the taxonomy is not a miss. The job runs daily: what the loads
    # brought since its last run is the few percent of slack.
    Assertion(
        "coverage.contracts_classified_by_cpv", COVERAGE,
        "Recent contracts link to their CPV code", WARN, "cypher",
        "MATCH (c:Contract) WHERE c.publication_date >= toString(date() - duration('P90D')) "
        "AND c.cpv IS NOT NULL AND EXISTS { MATCH (:Cpv {code: c.cpv}) } "
        "RETURN count(c) AS total, "
        "count(CASE WHEN EXISTS { (c)-[:CLASSIFIED_AS]->() } THEN 1 END) AS covered",
        min_coverage(0.95, "contracts of the last 90 days CLASSIFIED_AS their CPV code"),
        "99.9% of contract CPV codes are taxonomy codes (prod, 2026-12-19). Far fewer "
        "linked means etl-link-by-keys stopped running or its cpv step broke.",
    ),
    Assertion(
        "coverage.contracts_performed_in", COVERAGE,
        "Recent contracts link to their place of performance", WARN, "cypher",
        "MATCH (c:Contract) WHERE c.publication_date >= toString(date() - duration('P90D')) "
        "AND c.nuts IS NOT NULL AND EXISTS { MATCH (:NUTSRegion {code: c.nuts}) } "
        "RETURN count(c) AS total, "
        "count(CASE WHEN EXISTS { (c)-[:PERFORMED_IN]->() } THEN 1 END) AS covered",
        min_coverage(0.95, "contracts of the last 90 days PERFORMED_IN their NUTS region"),
        "94% of contract NUTS codes are :NUTSRegion nodes (the rest are older NUTS "
        "versions, not counted here).",
    ),
    Assertion(
        "coverage.final_votes_have_voters", COVERAGE,
        "Final votes of the European Parliament link to the members who voted", WARN,
        "cypher",
        "MATCH (v:ParliamentVote) WHERE v.final = true "
        "AND v.sitting_date >= toString(date() - duration('P365D')) "
        "RETURN count(v) AS total, "
        "count(CASE WHEN EXISTS { ()-[:VOTED]->(v) } THEN 1 END) AS covered",
        min_coverage(0.95, "final votes of the last year with VOTED edges"),
        "Every final vote is a roll call with named voters, so each should have edges a "
        "day after it is loaded.",
    ),
    Assertion(
        "coverage.sanctions_designated_by", COVERAGE,
        "Sanctioned persons and entities link to the act that listed them", WARN, "cypher",
        "MATCH (s:SanctionedEntity) RETURN count(s) AS total, "
        "count(CASE WHEN EXISTS { (s)-[:DESIGNATED_BY]->() } THEN 1 END) AS covered",
        min_coverage(0.95, "sanctioned persons and entities DESIGNATED_BY an act"),
        "6,422 of 6,443 resolve on prod (2026-12-19); the rest cite a corrigendum or a "
        "mistyped number. Fewer means the legal-basis format changed or acts are missing "
        "from the legal mirror.",
    ),
    Assertion(
        "coverage.listings_traded_on_venue", COVERAGE,
        "Listings with a MIC link to their trading venue", WARN, "cypher",
        "MATCH (l:Listing) WHERE l.mic IS NOT NULL AND EXISTS { MATCH (:Venue {mic: l.mic}) } "
        "RETURN count(l) AS total, "
        "count(CASE WHEN EXISTS { (l)-[:TRADED_ON]->() } THEN 1 END) AS covered",
        min_coverage(0.97, "listings with a known MIC TRADED_ON their venue"),
        "Every MIC a listing carries was a :Venue on prod (2026-12-19).",
    ),
    Assertion(
        "coverage.lobbyists_follow_cited_acts", COVERAGE,
        "Lobbyists citing an EU regulation by number link to acts", WARN, "cypher",
        "MATCH (l:Lobbyist) WHERE l.detail_eu_legislative_proposals CONTAINS 'Regulation (EU) 20' "
        "RETURN count(l) AS total, "
        "count(CASE WHEN EXISTS { (l)-[:FOLLOWS]->(:LegalAct) } THEN 1 END) AS covered",
        min_coverage(0.9, "lobbyists citing 'Regulation (EU) 20..' that FOLLOW an act"),
        "2,031 of the 2,037 lobbyists citing an act by number cite one the legal mirror "
        "holds (prod, 2026-12-19).",
    ),
]


def by_id() -> dict[str, Assertion]:
    return {a.id: a for a in ASSERTIONS}


# Cheap import-time guard: assertion ids must be unique.
if len(by_id()) != len(ASSERTIONS):  # pragma: no cover - guard
    raise RuntimeError("duplicate assertion id in catalog")
