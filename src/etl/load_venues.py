"""Trading venues from the ISO 10383 Market Identifier Code (MIC) list.

A Listing names the venue it trades on by MIC (FIRDS) or by an OpenFIGI
exchange code (OpenFIGI, ESEF), and until now nothing in the graph said what
a venue is. This loader reads the ISO 10383 list, published monthly by its
registration authority, and emits one UpsertVenue per MIC: name, operator
and its LEI, market category (regulated market, trading facility, ...),
country, city, status and dates, field for field. Expired MICs stay in the
list with status EXPIRED, and so in the graph.

The country is also given as ISO 3166 alpha-3 (pycountry), the code the
graph's companies carry; 'ZZ' (no country) has none.

A record is emitted every run, changed or not: the list is ~2,900 rows and
an UpsertVenue that changes nothing changes nothing.

Usage::

    python -m src.etl.load_venues --dry-run
    python -m src.etl.load_venues --file /tmp/ISO10383_MIC.csv
"""
from __future__ import annotations

import argparse
import csv
import io
import logging
import sys
import uuid
from collections import Counter

import httpx
import pycountry
from fontem_event_schemas import builders
from fontem_events import EventLog

from src.etl._http import HTTP_HEADERS
from src.etl.data_description import DataDescription
from src.etl.dry_run_log import DryRunEventLog
# The IRI base other loaders write; reused rather than spelled again.
from src.etl.load_ftm import _IRI as IRI_BASE

DESCRIPTION = DataDescription(
    producer="load_venues",
    label="Trading Venues (ISO 10383 MIC)",
    theme="securities",
    summary="Every stock exchange, trading platform and market segment that has a "
            "Market Identifier Code, with its country, operator and kind of market.",
    entities=("Venue",),
    coverage=(
        "All venues in the ISO 10383 list, worldwide, including ones that have closed "
        "(status EXPIRED). A venue is a market, not a listing: which companies trade where "
        "comes from their listings."
    ),
    upstream="ISO 10383 Market Identifier Codes (SWIFT, registration authority)",
    update_freq="monthly",
    answers=(
        "Which exchanges and trading platforms are there in Portugal?",
        "Is this venue a regulated market or a multilateral trading facility?",
        "Who operates the Lisbon stock exchange, and what is its LEI?",
        "Which trading venues have closed?",
    ),
    use=("Names, countries, operators and market categories of trading venues, so a "
         "company's listings can say where it trades and which is its home market. The "
         "ISO 10383 file is downloaded monthly and loaded into the graph."),
    references=(
        {
            "name": "ISO 10383 Market Identifier Codes",
            "publisher": "ISO 10383 Registration Authority (SWIFT)",
            "url": "https://www.iso20022.org/market-identifier-codes",
        },
    ),
)

logger = logging.getLogger(__name__)

PRODUCER = "load_venues"
MIC_CSV_URL = "https://www.iso20022.org/sites/default/files/ISO10383_MIC/ISO10383_MIC.csv"

# The run's one-line outcome; src.etl._run_wrapper copies it into etl_run.
LAST_SUMMARY: str | None = None

#: ISO 10383 column -> UpsertVenue field. The header must be exactly these
#: columns in this order: a renamed or added column stops the run rather
#: than shifting every field one place.
COLUMNS: tuple[tuple[str, str], ...] = (
    ("MIC", "mic"),
    ("OPERATING MIC", "operating_mic"),
    ("OPRT/SGMT", "level"),
    ("MARKET NAME-INSTITUTION DESCRIPTION", "name"),
    ("LEGAL ENTITY NAME", "operator_name"),
    ("LEI", "operator_lei"),
    ("MARKET CATEGORY CODE", "market_category"),
    ("ACRONYM", "acronym"),
    ("ISO COUNTRY CODE (ISO 3166)", "country_iso2"),
    ("CITY", "city"),
    ("WEBSITE", "website"),
    ("STATUS", "status"),
    ("CREATION DATE", "created"),
    ("LAST UPDATE DATE", "updated"),
    ("LAST VALIDATION DATE", "validated"),
    ("EXPIRY DATE", "expires"),
    ("COMMENTS", "comments"),
)
_DATES = ("created", "updated", "validated", "expires")


def fetch_csv(url: str = MIC_CSV_URL, client: httpx.Client | None = None) -> str:
    """The published list, as text."""
    get = client.get if client is not None else httpx.get
    resp = get(url, headers=HTTP_HEADERS, timeout=60, follow_redirects=True)
    resp.raise_for_status()
    return resp.content.decode("utf-8-sig")


def _date(value: str) -> str | None:
    """'20050627' -> '2005-06-27'; blank -> None."""
    value = value.strip()
    if not value:
        return None
    if len(value) != 8 or not value.isdigit():
        raise ValueError(f"not a YYYYMMDD date: {value!r}")
    return f"{value[:4]}-{value[4:6]}-{value[6:]}"


def alpha3(iso2: str | None) -> str | None:
    """ISO 3166 alpha-2 -> alpha-3, None where the list has no country."""
    if not iso2:
        return None
    record = pycountry.countries.get(alpha_2=iso2)
    return record.alpha_3 if record else None


def parse(text: str, source: str = MIC_CSV_URL) -> list[dict]:
    """UpsertVenue payloads, one per row, in file order."""
    reader = csv.reader(io.StringIO(text))
    header = [h.strip() for h in next(reader, [])]
    if tuple(header) != tuple(col for col, _ in COLUMNS):
        raise RuntimeError(f"unexpected ISO 10383 header: {header!r}")
    out = []
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        if len(row) != len(COLUMNS):
            raise RuntimeError(f"ISO 10383 row with {len(row)} columns: {row!r}")
        rec = {field: cell.strip() for (_, field), cell in zip(COLUMNS, row)}
        for field in _DATES:
            rec[field] = _date(rec[field])
        rec["country"] = alpha3(rec["country_iso2"])
        mic, operating_mic = rec.pop("mic"), rec.pop("operating_mic")
        level, name, status = rec.pop("level"), rec.pop("name"), rec.pop("status")
        out.append(builders.upsert_venue(
            mic=mic, operating_mic=operating_mic, level=level, name=name,
            status=status, source=source, **rec))
    return out


def emit(log, venues: list[dict]) -> int:
    """One batch, one UpsertVenue per venue."""
    with log.batch(uuid.uuid4(), producer=PRODUCER) as batch:
        for venue in venues:
            batch.upsert("UpsertVenue", iri=f"{IRI_BASE}Venue/{venue['mic']}",
                         domain="venue", payload=venue)
    return len(venues)


def main(argv=None) -> int:
    """CLI entry point."""
    global LAST_SUMMARY  # pylint: disable=global-statement
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="parse and count; emit nothing")
    parser.add_argument("--file", default=None,
                        help="read this ISO 10383 CSV instead of downloading it")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.file:
        with open(args.file, encoding="utf-8-sig") as fh:
            text = fh.read()
    else:
        text = fetch_csv()
    venues = parse(text)
    status = Counter(v["status"] for v in venues)
    no_country = sum(1 for v in venues if "country" not in v)
    log = DryRunEventLog() if args.dry_run else EventLog.from_env()
    try:
        emitted = emit(log, venues)
    finally:
        log.close()
    LAST_SUMMARY = (f"{emitted} venues ({status['ACTIVE'] + status['UPDATED']} current, "
                    f"{status['EXPIRED']} expired, {no_country} without a country)"
                    + (" (dry run)" if args.dry_run else ""))
    logger.info("done: %s", LAST_SUMMARY)
    return 0


if __name__ == "__main__":
    sys.exit(main())
