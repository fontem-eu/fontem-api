"""The annual accounts French companies file with the registry (INPI,
"comptes annuels") into the stats store's ``inpi`` schema (France source 3,
gitops#817).

    python -m src.etl.load_inpi_accounts                  # the newest kept stock
    python -m src.etl.load_inpi_accounts --fetch          # list INPI's FTP first
    python -m src.etl.load_inpi_accounts --entries 20     # the first 20 entries
    python -m src.etl.load_inpi_accounts --siren 314685454,775670417

``--fetch`` lists INPI's FTP and keeps a stock file not kept yet
(src/inpi/ftp.py: one connection, paced, resumable, off-peak only), under
the edgar-data export every environment reads; only prod holds the FTP
account. The load then reads the newest kept stock entry by entry
(src/inpi/accounts.py) and writes each filing that is new or that INPI
changed since (another ``updatedAt``). A stock already loaded whole is not
read again unless ``--reload``.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from src.etl.data_description import DataDescription
from src.inpi import accounts, ftp

logger = logging.getLogger(__name__)

DESCRIPTION = DataDescription(
    producer="load_inpi_accounts",  # a literal: the registry reads it without importing
    label="Filed annual accounts (France, INPI)",
    theme="corporate",
    summary=(
        "The annual accounts French companies file with the commercial courts' registry, "
        "as the national industrial property office (INPI) publishes them: balance sheet "
        "and income statement line by line (capital, equity, total assets, holdings in "
        "other companies, revenue, results, corporate tax), for complete, simplified and "
        "consolidated accounts."
    ),
    entities=("inpi.account", "inpi.key_figures", "inpi.stock"),
    coverage=(
        "Held in the statistics warehouse, not the knowledge graph: read the documentation "
        "article store-accounts, then query it with SQL (inpi.key_figures for the headline "
        "figures, inpi.account for every line). Companies registered in France that file "
        "accounts, by SIREN: about 6.6 million filings in INPI's stock of March 2026, "
        "about 700,000 a year for closings 2016 to 2024 (fewer before, 2025 partial). "
        "Only accounts keyed in as data: accounts filed as PDF only are not there, and "
        "neither are companies that file confidentially (they are absent, not empty). "
        "About a quarter of the filings withhold the income statement "
        "(code_confidentialite 2). Amounts in the filing's currency, as filed, not audited "
        "by the registry; some filings are keyed with errors (a figure in the wrong line "
        "or unit), so check a surprising figure against the next year's comparative."
    ),
    upstream="INPI, Registre national des entreprises (RNE): comptes annuels, FTP stock",
    update_freq="monthly",
    answers=(
        "What were Agache's equity and net result each year?",
        "How much revenue did a French company report, and how did it change?",
        "Which French holding companies hold the largest participations?",
        "How much corporate tax did a company declare in its accounts?",
        "Which companies filed their accounts confidentially?",
    ),
    use=(
        "Monthly, the platform checks INPI's server for a new stock of filed accounts, "
        "keeps it once, and loads every filing, so a French company's figures can be read "
        "year by year next to who owns it."
    ),
    references=(
        {
            "name": "Comptes annuels, Registre national des entreprises",
            "publisher": "Institut national de la propriété industrielle (INPI)",
            "maintainer": "INPI",
            "url": "https://data.inpi.fr/",
            "licence": "Licence Ouverte 2.0",
            "licence_url": "https://www.etalab.gouv.fr/licence-ouverte-open-licence/",
        },
    ),
)

#: Read by src.etl._run_wrapper into events.etl_run.summary.
LAST_SUMMARY: str | None = None

#: More filings without an id, a SIREN or a closing date than this share fails
#: the run.
MAX_UNREADABLE_SHARE = 0.001

_is_stock = ftp.wanted(*ftp.ACCOUNTS_STOCK)


def _sirens(text: str) -> frozenset[str]:
    return frozenset(s.strip() for s in text.split(",") if s.strip())


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="load_inpi_accounts", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cache-dir", type=Path,
                        default=Path(os.environ.get("INPI_CACHE_DIR", "/edgar-data/inpi/stock")))
    fetching = parser.add_mutually_exclusive_group()
    fetching.add_argument("--fetch", action="store_true",
                          help="list INPI's FTP and keep a stock not kept yet")
    fetching.add_argument("--no-fetch", action="store_true",
                          help="load from the cache only (the default)")
    parser.add_argument("--fetch-only", action="store_true", help="fetch; load nothing")
    parser.add_argument("--force-hours", action="store_true",
                        help="fetch during INPI's working day (07:00-20:00 Paris)")
    parser.add_argument("--stock", type=Path, help="this stock file, not the newest kept")
    parser.add_argument("--entries", type=int, default=0, help="the first N entries only")
    parser.add_argument("--siren", type=_sirens, default=frozenset(),
                        help="these SIRENs only (comma-separated)")
    parser.add_argument("--limit", type=int, default=0, help="at most N filings (trials)")
    parser.add_argument("--reload", action="store_true",
                        help="read a stock already loaded whole again")
    return parser


def _fetch(cache_dir: Path, force_hours: bool) -> Counter:
    return ftp.fetch(ftp.Credentials.from_env(), cache_dir, _is_stock,
                     force_hours=force_hours)


def _summary(stock: Path, outcome: Counter, fetched: Counter) -> str:
    conf = ", ".join(f"{k.removeprefix('confidentiality_')}: {v}"
                     for k, v in sorted(outcome.items()) if k.startswith("confidentiality_"))
    kinds = ", ".join(f"{k.removeprefix('type_')}: {v}"
                      for k, v in sorted(outcome.items()) if k.startswith("type_"))
    return (f"{stock.name}: {outcome['entries']} entries ({outcome['entries_recovered']} "
            f"recovered), {outcome['filings']} filings: {outcome['new']} new, "
            f"{outcome['changed']} changed, {outcome['unchanged']} unchanged, "
            f"{outcome['deleted']} deleted, {outcome['unreadable']} unreadable; "
            f"confidentiality {{{conf}}}; types {{{kinds}}}; fetched {fetched.get('fetched', 0)} "
            f"file(s), {fetched.get('cached', 0)} kept already")


def _load(args: argparse.Namespace, stock: Path, fetched: Counter) -> tuple[str, int]:
    """Load the stock (or the slice asked for); returns the summary and the
    exit code."""
    only = accounts.Slice(entries=args.entries, sirens=args.siren, limit=args.limit)
    dsn = os.environ["STATS_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    with psycopg.connect(dsn, autocommit=True) as conn:
        accounts.ensure_schema(conn)
        if only.whole and not args.reload and accounts.stock_loaded(conn, stock.name):
            return (f"{stock.name} loaded whole already; nothing to do (fetched "
                    f"{fetched.get('fetched', 0)} file(s))"), 0
        started = datetime.now(timezone.utc)
        outcome = accounts.load_stock(conn, stock, only)
        if only.whole:
            accounts.record_stock(conn, stock, ftp.read_manifest(stock), outcome, started)
        held = accounts.held(conn)
    summary = (f"{_summary(stock, outcome, fetched)}; held {held['filings']} filings, "
               f"newest closing {held['newest_closing']}")
    read = outcome["filings"] + outcome["unreadable"]
    failed = (read and outcome["unreadable"] > MAX_UNREADABLE_SHARE * read) or (
        only.whole and not outcome["filings"])
    return summary, int(bool(failed))


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    global LAST_SUMMARY  # pylint: disable=global-statement
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    fetched: Counter = Counter()
    if args.fetch or args.fetch_only:
        try:
            fetched = _fetch(args.cache_dir, args.force_hours)
        except ftp.BusyHours as exc:
            LAST_SUMMARY = str(exc)
            logger.error("%s", exc)
            return 2
        logger.info("fetch: %s", dict(fetched))
    kept = ftp.kept(args.cache_dir, _is_stock)
    stock = args.stock or (kept[-1] if kept else None)
    if args.fetch_only:
        LAST_SUMMARY, code = f"fetched: {dict(fetched)}", 0
    elif stock is None or not stock.exists():
        LAST_SUMMARY, code = f"no stock kept under {args.cache_dir}", 1
    else:
        LAST_SUMMARY, code = _load(args, stock, fetched)
    logger.info("summary: %s", LAST_SUMMARY)
    return code


if __name__ == "__main__":
    sys.exit(main())
