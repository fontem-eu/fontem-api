"""
EU goods trade (Eurostat Comext) → events.entity_events
=======================================================
What every EU member state imports from and exports to every partner,
by product and month, from Eurostat's Comext bulk files (dataset
DS-045409, "EU trade since 1988 by HS2-4-6 and CN8").

Eurostat publishes 2002 onward in today's layout and 1988-2001 in an
older one, in a directory of its own: other column names, the same
alpha-2 codes. Those codes follow the map of their year, so a few name
countries that no longer exist (the Soviet Union, Czechoslovakia,
Yugoslavia), and Belgium includes Luxembourg until 1998, as Eurostat's
own figures do.

Grain
-----
One ``UpsertTradeFlow`` per (reporter, partner, HS heading, flow, year),
countries in alpha-3 like the rest of the graph,
carrying the twelve monthly values and quantities. The bulk files are
published at CN8 (eight digits, ~2.7M rows a month); this loader sums
them to the four-digit heading, where crude oil (2709), refined products
(2710) and gas (2711) are already separate. A month at heading level is
~0.95M non-zero cells; a year folds them into ~2.6M nodes instead of
~12M, which is what keeps the graph sized for its other tenants.

Next to the flows, one ``UpsertTradeTotal`` per (reporter, partner, flow,
year) sums them over every product, from the same rows: a country's page
and timeline read a few hundred totals a year instead of every heading
(Germany has ~190,000 flows a year). Totals are diffed and zeroed like
the flows, in the same transaction per reporter.

Rows Eurostat publishes as chapter-level buckets for confidential or
unallocated trade ('27XX': "trade of chapter 27, not elsewhere
specified") are kept as headings of their own, so the headings of a
pair still add up to its total. The TOTAL rows are not loaded: they are
used to check each file (see ``check_totals``).

What runs when
--------------
The daily CronJob reads the bulk listing, whose per-file timestamp moves
whenever Eurostat publishes or revises a month. Every year a changed
month belongs to is rebuilt from its monthly files and compared with the
:TradeFlow nodes already in the graph; only flows whose numbers differ
are emitted, and a flow the source no longer has is emitted as zeros.
The listing stamps are kept on a :TradeWatermark node (the TedWatermark
pattern). A day with no new release reads one HTML page and exits.

Comparing against the graph is also what makes a missed or failed load
heal itself: the next rebuild of that year finds the difference and
emits it. The first run, with no watermark, is the backfill; it works newest year
first, so a run cut off by its deadline has loaded the years people ask
about, and the next run carries on from the watermark.

Eurostat publishes the bulk files and the API from the same release,
so the API is not a faster way in. It is the independent check: after
each year, a sample of the largest and some random flows of its latest
month is fetched from the Comext API and must match what the files
said (``verify_against_api``).

A run fails (exit 3) when the newest month loaded is older than
``--max-data-age-days``, so the freshness monitor on this CronJob turns
red when Eurostat's releases stop arriving, not only when the job breaks.

Usage:
    python -m src.etl.load_eu_trade                  # daily sync / first backfill
    python -m src.etl.load_eu_trade --since 2002-01  # narrow the window
    python -m src.etl.load_eu_trade --years 2024     # rebuild a year regardless
    python -m src.etl.load_eu_trade --dry-run        # read and compare, emit nothing
    python -m src.etl.load_eu_trade --years 2024 --totals-only  # a year's totals alone
"""

from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import logging
import os
import re
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import py7zr
from fontem_event_schemas import builders
from fontem_events import EventLog
from neo4j import GraphDatabase

from src.etl._http import with_headers
from src.etl._http_retry import call_with_retry, get_with_retry
from src.etl.comext_codes import (FORMER_EUROSTAT, FORMER_LABELS, RETIRED_ISO2, iso2,
                                  to_eurostat_code, to_graph_code)
from src.etl.comext_labels import clean_country_label, current_cn_label, fetch_codelist
from src.etl.data_description import DataDescription
from src.services.location_service import LocationService

DESCRIPTION = DataDescription(
    producer="load_eu_trade",
    label="EU Goods Trade",
    theme="trade",
    summary=(
        "What each EU country imports from and exports to every other "
        "country, product by product and month by month."
    ),
    entities=("TradeFlow", "TradeTotal", "Country", "HsCode"),
    coverage=(
        "The 27 EU member states as reporters and every partner country, "
        "inside and outside the EU. Goods at four-digit HS heading level "
        "(for example 2709 crude oil, 2711 petroleum gas), monthly value in "
        "euro and net mass in kg, from January 1988 to Eurostat's latest "
        "release, which trails the month by about seven weeks. Reporters "
        "are the member states of the time until 1998 (twelve, fifteen from "
        "1995; Belgium includes Luxembourg, and Germany is West Germany "
        "until 1990), all 27 of today's members from 1999, and the United "
        "Kingdom until 2020. Partners that no longer exist keep their own "
        "codes: the Soviet Union (SUN, until 1992, then Russia), East "
        "Germany (DDR), Czechoslovakia (CSK), Yugoslavia (YUG), Serbia and "
        "Montenegro (SCG). Values before 1999 are in ECU, which Eurostat "
        "carries into euro one to one. Until 1996 Eurostat books trade whose "
        "products are confidential as heading 0090 under the real partner, "
        "offset by negative entries under the confidential partners (QX, QY, "
        "QZ); the offsets are not loaded, so a member state's total over "
        "every partner is a few percent high in those years, while its trade "
        "with each country is exact. Services "
        "and finer product codes are not included. Some countries publish "
        "energy imports as confidential: Germany's and Austria's pipeline gas "
        "appears as heading 27XX from partner QZ or QY, not from Russia or "
        "Norway, so a missing partner there is not an absence of trade."
    ),
    upstream="Eurostat Comext (DS-045409)",
    update_freq="monthly",
    answers=(
        "How much crude oil Hungary imported from Russia each month of 2025",
        "Which EU countries import the most petroleum gas from Norway",
        "What Germany exports to China, by product",
        "How EU imports of a product from one country changed after 2022",
    ),
    use=("What each EU country imports from and exports to every other country, by product and "
         "month since 1988: the country pages and their timelines. Eurostat's bulk files are "
         "checked daily and a new release is loaded through the event log into the graph."),
    references=(
        {
            "name": "EU trade since 1988 by HS2-4-6 and CN8 (DS-045409), Comext",
            "publisher": "Eurostat",
            "maintainer": "Eurostat, Trade in goods unit",
            "url": "https://ec.europa.eu/eurostat/web/international-trade-in-goods/database",
            "licence": ("Eurostat copyright notice: reuse authorised provided the source is "
                        "acknowledged (with exceptions for the commercial reuse of some partner "
                        "data)"),
            "licence_url": "https://ec.europa.eu/eurostat/help/copyright-notice",
            "citation": "Source: Eurostat, DS-045409",
        },
    ),
)

logger = logging.getLogger(__name__)

PRODUCER = "load_eu_trade"
DOMAIN = "eu_trade"
SOURCE = "eurostat-comext"
DEFAULT_SINCE = "1988-01"
WATERMARK_ID = "comext-products"
ID = "http://data.fontem.eu/id"

_FILES = "https://ec.europa.eu/eurostat/api/dissemination/files/?sort=1"
LISTING_URL = _FILES + "&dir=comext%2F{directory}"
DOWNLOAD_URL = _FILES + "&downfile=comext%2F{directory}%2F{name}"
CURRENT_DIR = "COMEXT_DATA%2FPRODUCTS"
HISTORICAL_DIR = "COMEXT_HISTORICAL_DATA%2FPRODUCTS_1988_2001"
#: The first year in CURRENT_DIR; the years before it are in HISTORICAL_DIR.
CURRENT_FROM = 2002
API_BASE = "https://ec.europa.eu/eurostat/api/comext/dissemination"
DATA_URL = API_BASE + "/statistics/1.0/data/DS-045409"

FLOWS = {1: "import", 2: "export"}
FLOW_CODES = {name: code for code, name in FLOWS.items()}
KEY = ["reporter", "partner", "product", "flow"]
MONTHS = range(1, 13)

#: Today's member states, alpha-3. A reporter outside this set (the UK
#: before 2021) is still loaded; the set only feeds the Country description.
EU27 = frozenset(
    "AUT BEL BGR CYP CZE DEU DNK EST ESP FIN FRA GRC HRV HUN IRL ITA LTU LUX "
    "LVA MLT NLD POL PRT ROU SWE SVN SVK".split()
)
#: Where a country's ISO alpha-2 is not its NUTS code (Greece EL; the UK
#: has no NUTS-2024 node, but UK is its older code).
NUTS_CODE = {"GR": "EL", "GB": "UK"}

_COUNTRY = re.compile(r"^[A-Z]{2}$")
_HEADING = re.compile(r"^[0-9]{2}[0-9A-Z]{2}$")
_LISTING_ROW = re.compile(
    r">full(?:_v2_)?(\d{4})(\d{2})\.7z</a></td>\s*<td title=\"(\d+) bytes\">"
    r"[^<]*</td>\s*<td[^>]*>7z</td>\s*<td>[^<]*?"
    r"(\d\d/\d\d/\d{4} \d\d:\d\d:\d\d)</td>"
)
_CSV_COLUMNS = {
    "REPORTER": "category", "PARTNER": "category", "PRODUCT_NC": "category",
    "FLOW": "int8", "VALUE_EUR": "float64", "QUANTITY_KG": "int64",
}
#: The 1988-2001 files' names for the same columns.
_HISTORICAL_COLUMNS = {
    "DECLARANT_ISO": "REPORTER", "PARTNER_ISO": "PARTNER",
    "PRODUCT_NC": "PRODUCT_NC", "FLOW": "FLOW", "VALUE_IN_EUROS": "VALUE_EUR",
    "QUANTITY_IN_KG": "QUANTITY_KG",
}
#: How far the product rows of a file may drift from its TOTAL rows. On
#: the 2026-08 file they agree to the euro (EUR 549.7bn both ways); a
#: truncated or half-written file misses by far more.
TOTALS_TOLERANCE = 0.005
#: Key packing in year_table: Comext has ~250 partner codes and ~1,900
#: heading-level codes (headings plus their XX/SS/... buckets).
_PARTNER_SLOTS = 1024
_PRODUCT_SLOTS = 8192

#: Set by main(); _run_wrapper stores it on the etl_run row.
LAST_SUMMARY: str | None = None


class TotalsMismatch(RuntimeError):
    """A bulk file whose product rows do not add up to its TOTAL rows."""


# ── Listing ───────────────────────────────────────────────────────────


def parse_listing(html: str) -> dict[str, str]:
    """``{"2026-08": "20/10/2026 16:03:31 25760599", ...}`` for every
    monthly file. The stamp is the publication time plus the byte size:
    either moving means Eurostat published that month again. The
    ``YYYY52`` files are annual totals and are skipped — the months
    already hold them."""
    out: dict[str, str] = {}
    for year, month, size, stamp in _LISTING_ROW.findall(html):
        if 1 <= int(month) <= 12:
            out[f"{year}-{month}"] = f"{stamp} {size}"
    return out


def months_to_rebuild(
    listing: dict[str, str], stamps: dict[str, str], since: str,
    force_years: frozenset[int] = frozenset(),
) -> dict[int, list[str]]:
    """Every year with a month whose stamp moved since the last load (or
    that was asked for), mapped to ALL of its published months: a
    :TradeFlow carries the whole year, so one revised month means the
    year is rebuilt from all of them."""
    eligible = sorted(p for p in listing if p >= since)
    years = {int(p[:4]) for p in eligible if stamps.get(p) != listing[p]}
    years |= {y for y in force_years if any(p[:4] == str(y) for p in eligible)}
    return {y: [p for p in eligible if p[:4] == str(y)] for y in sorted(years)}


def _today() -> dt.date:
    return dt.date.today()


def data_age_days(period: str, today: dt.date) -> int:
    """Days between the end of ``period`` (YYYY-MM) and ``today``."""
    year, month = int(period[:4]), int(period[5:])
    end = dt.date(year, month, calendar.monthrange(year, month)[1])
    return (today - end).days


# ── Bulk files ────────────────────────────────────────────────────────


def _historical(period: str) -> bool:
    return int(period[:4]) < CURRENT_FROM


def fetch_month(period: str, workdir: Path) -> Path:
    """Download and unpack one monthly file; returns the CSV path. The
    archive is deleted once unpacked: a backfill streams ~460 of them
    through a pod's ephemeral disk."""
    directory, prefix = ((HISTORICAL_DIR, "full") if _historical(period)
                         else (CURRENT_DIR, "full_v2_"))
    name = f"{prefix}{period.replace('-', '')}.7z"
    archive = workdir / name

    def _download() -> None:
        with httpx.stream(
            "GET", DOWNLOAD_URL.format(directory=directory, name=name),
            headers=with_headers(),
            timeout=httpx.Timeout(60.0, read=300.0), follow_redirects=True,
        ) as resp:
            resp.raise_for_status()
            with archive.open("wb") as fh:
                for chunk in resp.iter_bytes(1 << 20):
                    fh.write(chunk)

    call_with_retry(_download, max_attempts=4, base_delay=10.0,
                    retry_on=(httpx.TransportError, httpx.HTTPStatusError))
    with py7zr.SevenZipFile(archive) as z:
        names = [n for n in z.getnames() if n.endswith(".dat")]
        if len(names) != 1:
            raise ValueError(f"{name}: expected one .dat, found {names}")
        z.extract(path=workdir, targets=names)
    archive.unlink()
    return workdir / names[0]


def check_totals(products_eur: float, totals_eur: float, period: str) -> None:
    """The TOTAL rows are Eurostat's own all-products sums. They do not
    always match one (reporter, partner) pair to the cent, but over the
    whole file the product rows must add up to them."""
    if totals_eur <= 0:
        logger.warning("%s: no TOTAL rows to check the file against", period)
        return
    drift = abs(products_eur - totals_eur) / totals_eur
    if drift > TOTALS_TOLERANCE:
        raise TotalsMismatch(
            f"{period}: product rows sum to EUR {products_eur:,.0f}, TOTAL "
            f"rows to EUR {totals_eur:,.0f} ({drift:.2%} apart)"
        )


def aggregate_month(source, period: str) -> pd.DataFrame:
    """One monthly bulk file summed to (reporter, partner, heading, flow).

    Statistical procedures (normal, inward/outward processing) are added
    together, which is what the API's own figures do."""
    columns = (_HISTORICAL_COLUMNS if _historical(period)
               else {c: c for c in _CSV_COLUMNS})
    # keep_default_na=False: pandas reads "NA" as missing by default, and
    # NA is Namibia — 1,746 rows of the 2026-08 file vanished that way.
    df = pd.read_csv(source, usecols=list(columns),
                     dtype={theirs: _CSV_COLUMNS[ours] for theirs, ours in columns.items()},
                     keep_default_na=False, na_values=[]).rename(columns=columns)
    total = (df["PRODUCT_NC"] == "TOTAL").to_numpy()
    check_totals(float(df.loc[~total, "VALUE_EUR"].sum()),
                 float(df.loc[total, "VALUE_EUR"].sum()), period)
    df = df.loc[~total & df["FLOW"].isin(list(FLOWS)).to_numpy()]
    heading = {c: str(c)[:4] for c in df["PRODUCT_NC"].cat.categories}
    df = df.assign(product=df["PRODUCT_NC"].map(heading).astype("category"))
    valid = (
        df["REPORTER"].astype(str).str.fullmatch(_COUNTRY.pattern)
        & df["PARTNER"].astype(str).str.fullmatch(_COUNTRY.pattern)
        & df["product"].astype(str).str.fullmatch(_HEADING.pattern)
    )
    if dropped := int((~valid).sum()):
        logger.warning("%s: %d rows with codes outside the schema skipped",
                       period, dropped)
    year = int(period[:4])
    # Per category, not per row. Two codes can name one country (XM and ME,
    # both Montenegro in 2008): the groupby below adds them together.
    df = df.loc[valid]
    df = df.assign(**{
        col: df[col].map({c: to_graph_code(str(c), year)
                          for c in df[col].cat.categories}).astype("category")
        for col in ("REPORTER", "PARTNER")})
    out = (
        df
        .groupby(["REPORTER", "PARTNER", "product", "FLOW"],
                 observed=True, sort=False)[["VALUE_EUR", "QUANTITY_KG"]]
        .sum()
        .reset_index()
        .rename(columns={"REPORTER": "reporter", "PARTNER": "partner",
                         "FLOW": "flow", "VALUE_EUR": "value",
                         "QUANTITY_KG": "qty"})
    )
    out["flow"] = out["flow"].map(FLOWS).astype("category")
    out = _without_negatives(out, period)
    for col in ("reporter", "partner", "product"):
        out[col] = out[col].astype(str).astype("category")
    return out


def _without_negatives(cells: pd.DataFrame, period: str) -> pd.DataFrame:
    """Cells a flow can hold: value and mass at least zero.

    Until 1996 Eurostat books trade whose products are confidential as
    heading 0090 under the real partner, and offsets it with negative 0090
    entries under the confidential partners (QX, QY, QZ); per reporter and
    flow the two net to zero. The positive side is real bilateral trade (30%
    of Germany's imports from the USSR in June 1990), so it stays; the
    offsets cannot be a flow and are skipped, which leaves a reporter's
    total over all partners high by them. A negative mass on a positive
    value is set to zero."""
    negative = cells["value"] < 0
    if skipped := int(negative.sum()):
        logger.warning("%s: %d cells with a negative value skipped (EUR %.0f), "
                       "Eurostat's offsets for confidential partners", period,
                       skipped, float(cells.loc[negative, "value"].sum()))
    cells = cells.loc[~negative]
    if clamped := int((cells["qty"] < 0).sum()):
        logger.warning("%s: %d cells with a negative mass set to 0", period, clamped)
        cells = cells.assign(qty=cells["qty"].clip(lower=0))
    return cells


class _KeyBook:
    """Packs (reporter, partner, product, flow) into one int64 and back,
    with code books shared across the months of a year."""

    def __init__(self):
        self.books: dict[str, dict[str, int]] = {
            "reporter": {}, "partner": {}, "product": {}}

    def _codes(self, series: pd.Series, name: str) -> np.ndarray:
        book = self.books[name]
        local = np.array([book.setdefault(str(c), len(book))
                          for c in series.cat.categories], dtype=np.int64)
        return local[series.cat.codes.to_numpy()]

    def pack(self, df: pd.DataFrame) -> np.ndarray:
        code = self._codes(df["reporter"], "reporter")
        code = code * _PARTNER_SLOTS + self._codes(df["partner"], "partner")
        code = code * _PRODUCT_SLOTS + self._codes(df["product"], "product")
        if (len(self.books["partner"]) > _PARTNER_SLOTS
                or len(self.books["product"]) > _PRODUCT_SLOTS):
            raise ValueError("more partner or product codes than the key packs")
        return code * 2 + (df["flow"].astype(str) == "export").to_numpy()

    def unpack(self, keys: np.ndarray) -> pd.DataFrame:
        rest, is_export = np.divmod(keys, 2)
        rest, product = np.divmod(rest, _PRODUCT_SLOTS)
        reporter, partner = np.divmod(rest, _PARTNER_SLOTS)
        cats = {name: list(book) for name, book in self.books.items()}
        return pd.DataFrame({
            "reporter": pd.Categorical.from_codes(reporter, categories=cats["reporter"]),
            "partner": pd.Categorical.from_codes(partner, categories=cats["partner"]),
            "product": pd.Categorical.from_codes(product, categories=cats["product"]),
            "flow": pd.Categorical(np.where(is_export == 1, "export", "import")),
        })


def year_table(months: dict[int, pd.DataFrame]) -> pd.DataFrame:
    """Monthly aggregates → one row per flow, columns v1..v12 and q1..q12.

    Keys are packed into one int64 per cell and the months scattered into
    two (flows × 12) arrays. A pandas pivot of the same ~11M cells peaked
    at 2.6 GB; this stays near the size of its output."""
    book = _KeyBook()
    packed = [(book.pack(df), month, df) for month, df in months.items()]
    uniq, row = np.unique(np.concatenate([k for k, _, _ in packed]),
                          return_inverse=True)
    col = np.concatenate([np.full(len(k), month - 1) for k, month, _ in packed])
    v = np.zeros((len(uniq), 12))
    q = np.zeros((len(uniq), 12), dtype=np.int64)
    # Each (flow, month) appears once — aggregate_month already summed it.
    v[row, col] = np.concatenate([df["value"].to_numpy(np.float64) for _, _, df in packed])
    q[row, col] = np.concatenate([df["qty"].to_numpy(np.int64) for _, _, df in packed])
    table = book.unpack(uniq)
    for m in MONTHS:
        table[f"v{m}"] = v[:, m - 1]
        table[f"q{m}"] = q[:, m - 1]
    return table


def total_table(table: pd.DataFrame) -> pd.DataFrame:
    """A ``year_table`` summed over every product: one row per reporter,
    partner and flow. From the flows' own rows, so a total always equals
    its flows; Eurostat's TOTAL line can differ by a few percent a pair."""
    months = [f"{c}{m}" for c in "vq" for m in MONTHS]
    return table.groupby(["reporter", "partner", "flow"], sort=True,
                         observed=True, as_index=False)[months].sum()


# ── Graph state ───────────────────────────────────────────────────────


def flow_id(reporter: str, partner: str, product: str, flow: str,
            year: int) -> str:
    """Matches the sink's ``trade_flow_id``: ``HUN-RUS-2709-import-2025``."""
    return f"{reporter}-{partner}-{product}-{flow}-{year}"


def total_id(reporter: str, partner: str, flow: str, year: int) -> str:
    """Matches the sink's ``trade_total_id``: ``DEU-RUS-export-2014``."""
    return f"{reporter}-{partner}-{flow}-{year}"


class Graph:
    """What the graph already holds — read to diff against, never
    written except for the watermark."""

    def __init__(self, driver):
        self._driver = driver

    def _rows(self, cypher: str, **params) -> list:
        with self._driver.session() as session:
            return list(session.run(cypher, **params))

    def watermark(self) -> dict[str, str]:
        rows = self._rows(
            "MATCH (w:TradeWatermark {id: $id}) RETURN w.stamps AS stamps",
            id=WATERMARK_ID)
        return json.loads(rows[0]["stamps"]) if rows and rows[0]["stamps"] else {}

    def save_watermark(self, stamps: dict[str, str]) -> None:
        latest = max(stamps) if stamps else None
        with self._driver.session() as session:
            session.run(
                "MERGE (w:TradeWatermark {id: $id}) "
                "SET w.stamps = $stamps, w.latest_period = $latest, "
                "w.updated_at = datetime()",
                id=WATERMARK_ID, stamps=json.dumps(stamps, sort_keys=True),
                latest=latest)

    def _months_by_id(self, cypher: str, **params) -> dict[str, tuple]:
        return {r["id"]: (list(r["v"] or []), list(r["q"] or []))
                for r in self._rows(cypher, **params)}

    def flows(self, year: int, reporter: str) -> dict[str, tuple]:
        return self._months_by_id(
            # The (reporter, year) index: the reporter's alone reads every
            # year it has to keep one (fontem-neo4j-sink #233).
            "MATCH (f:TradeFlow) USING INDEX f:TradeFlow(reporter, year) "
            "WHERE f.reporter = $reporter AND f.year = $year "
            "RETURN f.flow_id AS id, f.monthly_value_eur AS v, "
            "f.monthly_quantity_kg AS q",
            reporter=reporter, year=year)

    def totals(self, year: int, reporter: str) -> dict[str, tuple]:
        return self._months_by_id(
            # A reporter has some 20,000 totals over every year
            # (fontem-neo4j-sink #236 indexes reporter).
            "MATCH (t:TradeTotal) USING INDEX t:TradeTotal(reporter) "
            "WHERE t.reporter = $reporter AND t.year = $year "
            "RETURN t.total_id AS id, t.monthly_value_eur AS v, "
            "t.monthly_quantity_kg AS q",
            reporter=reporter, year=year)

    def labels(self, label: str) -> dict[str, str | None]:
        if label not in ("Country", "HsCode"):
            raise ValueError(label)
        rows = self._rows(f"MATCH (n:{label}) RETURN n.code AS code, "
                          f"n.label AS label")
        return {r["code"]: r["label"] for r in rows}

    def nuts_countries(self) -> set[str]:
        rows = self._rows("MATCH (n:Nuts) WHERE n.level = 0 RETURN n.code AS code")
        return {r["code"] for r in rows}

    def nuts_links(self) -> set[str]:
        rows = self._rows("MATCH (c:Country)-[:HAS_NUTS_REGION]->(:Nuts) "
                          "RETURN c.code AS code")
        return {r["code"] for r in rows}


def unchanged(prev: tuple | None, values: list[float], qty: list[int]) -> bool:
    """Whether the graph already holds these twelve months."""
    if prev is None:
        return False
    old_v, old_q = prev
    if len(old_v) != 12 or len(old_q) != 12:
        return False
    return (list(old_q) == qty
            and all(abs(a - b) < 0.006 for a, b in zip(old_v, values)))


@dataclass
class Taxonomy:
    """Country and HS-heading nodes, emitted ahead of the flows that point
    at them, and only when missing or relabelled."""
    countries: dict[str, str] = field(default_factory=dict)
    cn: dict[str, str] = field(default_factory=dict)
    in_graph_countries: dict[str, str | None] = field(default_factory=dict)
    in_graph_hs: dict[str, str | None] = field(default_factory=dict)
    nuts: set[str] = field(default_factory=set)
    linked: set[str] = field(default_factory=set)

    def country_events(self, codes: set[str]) -> list[dict]:
        out = []
        for code in sorted(codes):
            label = FORMER_LABELS.get(code) or clean_country_label(
                self.countries.get(to_eurostat_code(code), code))
            if self.in_graph_countries.get(code, "\0") == label:
                continue
            description = None
            if code in EU27:
                description = "EU member state"
            elif code in FORMER_EUROSTAT:
                description = ("Former country, in the trade data of the "
                               "years it existed")
            elif len(code) == 2 and code.startswith("Q"):
                description = ("Statistical partner code used by Eurostat, "
                               "not a country")
            out.append(builders.upsert_taxonomy_code(
                system="country", code=code, label=label, label_lang="en",
                level=0, description=description))
            self.in_graph_countries[code] = label
        return out

    def hs_events(self, headings: set[str]) -> list[dict]:
        codes = set(headings) | {h[:2] for h in headings}
        out = []
        for code in sorted(codes, key=lambda c: (len(c), c)):
            raw = self.cn.get(code)
            label = current_cn_label(raw) if raw else None
            if code in self.in_graph_hs and self.in_graph_hs[code] == label:
                continue
            out.append(builders.upsert_taxonomy_code(
                system="hs-code", code=code, label=label, label_lang="en",
                parent_code=code[:2] if len(code) > 2 else None,
                level=0 if len(code) == 2 else 1))
            self.in_graph_hs[code] = label
        return out

    @staticmethod
    def nuts_code(code: str) -> str:
        """The NUTS level-0 code of a country: 'GRC' → 'EL', 'SRB' → 'RS'."""
        alpha2 = iso2(code)
        return NUTS_CODE.get(alpha2, alpha2)

    def nuts_links_for(self, codes: set[str], relabelled: set[str]) -> list[str]:
        """Countries to link to their NUTS level-0 node: those not linked
        yet, plus any just re-emitted (Virtuoso replaces a subject whole,
        so a re-emitted Country loses the link triple there)."""
        out = []
        for code in sorted(c for c in codes if len(c) == 3):
            nuts = self.nuts_code(code)
            if nuts in self.nuts and (code not in self.linked or code in relabelled):
                out.append(code)
                self.linked.add(code)
        return out


def emit_taxonomy(log: EventLog, taxonomy: Taxonomy, countries: set[str],
                  headings: set[str]) -> dict[str, int]:
    country_events = taxonomy.country_events(countries)
    hs_events = taxonomy.hs_events(headings)
    links = taxonomy.nuts_links_for(
        countries, {e["code"] for e in country_events})
    if not (country_events or hs_events or links):
        return {"countries": 0, "hs_codes": 0, "nuts_links": 0}
    with log.batch(uuid.uuid4(), producer=PRODUCER) as emit:
        for payload in country_events:
            emit.upsert("UpsertTaxonomyCode", domain=DOMAIN, payload=payload,
                        iri=f"{ID}/Country/{payload['code']}")
        for payload in hs_events:
            emit.upsert("UpsertTaxonomyCode", domain=DOMAIN, payload=payload,
                        iri=f"{ID}/HsCode/{payload['code']}")
        for code in links:
            nuts = Taxonomy.nuts_code(code)
            # Not the Country IRI: Virtuoso wipes the event's subject before
            # inserting, and the Country's label triples live there.
            emit.upsert(
                "UpsertRelationship", domain=DOMAIN,
                iri=f"{ID}/Country/{code}/nuts",
                payload=builders.upsert_relationship(
                    src_iri=f"{ID}/Country/{code}", dst_iri=f"{ID}/Nuts/{nuts}",
                    predicate="hasNutsRegion"))
    return {"countries": len(country_events), "hs_codes": len(hs_events),
            "nuts_links": len(links)}


# ── Flows ─────────────────────────────────────────────────────────────


@dataclass
class YearResult:
    year: int
    flows: int = 0
    emitted: int = 0
    zeroed: int = 0
    totals: int = 0
    totals_emitted: int = 0


def _months(row) -> tuple[list[float], list[int]]:
    return ([round(float(getattr(row, f"v{m}")), 2) for m in MONTHS],
            [int(getattr(row, f"q{m}")) for m in MONTHS])


def _reporter_payloads(rows: pd.DataFrame, reporter: str, year: int,
                       existing: dict[str, tuple], result: YearResult) -> list[dict]:
    """One reporter's flows that differ from ``existing`` (consumed as
    matched), then zeros for whatever ``existing`` has left over."""
    payloads = []
    for row in rows.itertuples(index=False):
        values, qty = _months(row)
        result.flows += 1
        prev = existing.pop(flow_id(reporter, row.partner, row.product,
                                    row.flow, year), None)
        if not unchanged(prev, values, qty):
            payloads.append(builders.upsert_trade_flow(
                reporter=reporter, partner=row.partner, product=row.product,
                flow=row.flow, year=year, monthly_value_eur=values,
                monthly_quantity_kg=qty, source=SOURCE))
    for fid, (old_v, old_q) in existing.items():
        if any(old_v) or any(old_q):
            payloads.append(_zeroed(fid))
            result.zeroed += 1
    return payloads


def _total_payloads(rows: pd.DataFrame, reporter: str, year: int,
                    existing: dict[str, tuple], result: YearResult) -> list[dict]:
    """``_reporter_payloads`` for the reporter's totals."""
    payloads = []
    for row in rows.itertuples(index=False):
        values, qty = _months(row)
        result.totals += 1
        if not unchanged(existing.pop(total_id(reporter, row.partner, row.flow, year), None),
                         values, qty):
            payloads.append(builders.upsert_trade_total(
                reporter=reporter, partner=row.partner, flow=row.flow, year=year,
                monthly_value_eur=values, monthly_quantity_kg=qty, source=SOURCE))
    for tid, (old_v, old_q) in existing.items():
        if any(old_v) or any(old_q):
            rep, partner, flow, _ = tid.split("-")
            payloads.append(builders.upsert_trade_total(
                reporter=rep, partner=partner, flow=flow, year=year,
                monthly_value_eur=[0.0] * 12, monthly_quantity_kg=[0] * 12,
                source=SOURCE))
    return payloads


def _zeroed(fid: str) -> dict:
    """A flow the source no longer has: the year re-stated as zeros. The
    sink ignores deletes, and zero is what the source now says."""
    reporter, partner, product, flow, year = fid.split("-")
    return builders.upsert_trade_flow(
        reporter=reporter, partner=partner, product=product, flow=flow,
        year=int(year), monthly_value_eur=[0.0] * 12,
        monthly_quantity_kg=[0] * 12, source=SOURCE)


def _emit_batch(log: EventLog, year: int, flows: list[dict], sums: list[dict]) -> None:
    """One reporter's flows and totals, in one transaction."""
    with log.batch(uuid.uuid4(), producer=PRODUCER, chunk=1000) as emit:
        for p in flows:
            fid = flow_id(p["reporter"], p["partner"], p["product"], p["flow"], year)
            emit.upsert("UpsertTradeFlow", domain=DOMAIN, payload=p,
                        iri=f"{ID}/TradeFlow/{fid}")
        for p in sums:
            tid = total_id(p["reporter"], p["partner"], p["flow"], year)
            emit.upsert("UpsertTradeTotal", domain=DOMAIN, payload=p,
                        iri=f"{ID}/TradeTotal/{tid}")


def emit_year(log: EventLog | None, graph: Graph | None, table: pd.DataFrame,
              year: int, *, totals_only: bool = False) -> YearResult:
    """Emit, reporter by reporter, every flow and total of ``table`` the
    graph does not already hold, and zeros for any it holds that the
    source dropped.

    ``log`` None is a dry run. ``graph`` None skips the comparison and
    emits everything (``--full``). ``totals_only`` leaves the flows
    alone, unread: it backfills the totals of years loaded before them.
    One transaction per reporter keeps each batch near 100k rows."""
    result = YearResult(year=year)
    totals = total_table(table)
    for reporter, rows in table.groupby("reporter", sort=True, observed=True):
        flows = [] if totals_only else _reporter_payloads(
            rows, reporter, year, graph.flows(year, reporter) if graph else {}, result)
        sums = _total_payloads(totals[totals["reporter"] == reporter], reporter, year,
                               graph.totals(year, reporter) if graph else {}, result)
        result.emitted += len(flows)
        result.totals_emitted += len(sums)
        if log is not None and flows + sums:
            _emit_batch(log, year, flows, sums)
    return result


# ── Cross-check against the API ───────────────────────────────────────


def api_value(reporter: str, partner: str, product: str, flow: str,
              period: str) -> float | None:
    """One cell of DS-045409 from the Comext API, in euro; None when the
    API has no value for it."""
    params = {
        "format": "JSON", "lang": "en", "freq": "M", "reporter": reporter,
        "partner": partner, "product": product, "flow": FLOW_CODES[flow],
        "indicators": "VALUE_IN_EUROS", "time": period,
    }
    resp = get_with_retry(DATA_URL, params=params,
                          timeout=httpx.Timeout(30.0, read=120.0))
    resp.raise_for_status()
    values = (resp.json().get("value") or {})
    return float(next(iter(values.values()))) if values else None


#: Partners a retired code was folded into (RETIRED_ISO2): in the years it
#: was used, the API's figure for today's code is only part of ours.
_FOLDED = frozenset(LocationService.alpha2_to_alpha3(c) for c in RETIRED_ISO2.values())


def _sample_cells(table: pd.DataFrame, col: str, sample: int,
                  seed: int) -> pd.DataFrame:
    """Half the largest non-zero cells of ``col``, half drawn at random.
    Chapter-level buckets ('27XX') are left out: the API has no such code;
    so are the partners in _FOLDED."""
    cells = table.loc[(table[col] > 0)
                      & table["product"].astype(str).str.fullmatch(r"\d{4}")
                      & ~table["partner"].isin(_FOLDED)]
    if cells.empty or sample <= 0:
        return cells.iloc[:0]
    top = cells.nlargest(sample // 2 or 1, col)
    rest = cells.drop(top.index)
    return pd.concat([top, rest.sample(min(len(rest), sample - len(top)),
                                       random_state=seed)])


def verify_against_api(table: pd.DataFrame, year: int, month: int,
                       sample: int, fetch=None) -> tuple[int, list[str]]:
    """Compare ``sample`` cells of ``month`` — half the largest flows, half
    drawn at random, seeded by the year so a rerun checks the same ones —
    with the API. Returns (cells checked, mismatches). A cell the API
    cannot be reached for is logged and not counted."""
    fetch = fetch or api_value
    col = f"v{month}"
    period = f"{year}-{month:02d}"
    checked, mismatches = 0, []
    for row in _sample_cells(table, col, sample, year).itertuples(index=False):
        ours = round(float(getattr(row, col)), 2)
        try:
            theirs = fetch(to_eurostat_code(row.reporter),
                           to_eurostat_code(row.partner), row.product,
                           row.flow, period)
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("API check %s/%s/%s/%s %s unavailable: %s",
                           row.reporter, row.partner, row.product, row.flow,
                           period, exc)
            continue
        checked += 1
        if theirs is None or abs(theirs - ours) > max(1.0, ours * 0.001):
            mismatches.append(
                f"{row.reporter}-{row.partner}-{row.product}-{row.flow} "
                f"{period}: files {ours:,.2f} vs API {theirs}")
    return checked, mismatches


# ── Entry point ───────────────────────────────────────────────────────


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Load EU goods trade (Eurostat Comext) as UpsertTradeFlow events")
    parser.add_argument("--since", default=DEFAULT_SINCE,
                        help="First month to load, YYYY-MM (default %(default)s)")
    parser.add_argument("--years", default="",
                        help="Comma-separated years to rebuild even if unchanged")
    parser.add_argument("--full", action="store_true",
                        help="Emit every flow instead of only those the graph lacks")
    parser.add_argument("--totals-only", action="store_true",
                        help="Emit only the totals of the years rebuilt, leaving their flows")
    parser.add_argument("--dry-run", action="store_true",
                        help="Read and compare; emit nothing, move no watermark")
    parser.add_argument("--verify", type=int, default=24,
                        help="Cells per year to cross-check with the API (0 = off)")
    parser.add_argument("--max-data-age-days", type=int, default=100,
                        help="Fail when the newest loaded month is older than this")
    parser.add_argument("--workdir", default=None,
                        help="Scratch directory for the bulk files (default: a temp dir)")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"\d{4}-\d{2}", args.since):
        parser.error("--since must be YYYY-MM")
    args.force_years = frozenset(int(y) for y in args.years.split(",") if y.strip())
    return args


def _load_taxonomy(graph: Graph) -> Taxonomy:
    return Taxonomy(
        countries=fetch_codelist("CXT_FREE_ISO"), cn=fetch_codelist("CXT_NC"),
        in_graph_countries=graph.labels("Country"),
        in_graph_hs=graph.labels("HsCode"),
        nuts=graph.nuts_countries(), linked=graph.nuts_links())


def _rebuild_year(year: int, periods: list[str], workdir: Path) -> pd.DataFrame:
    months = {}
    for period in periods:
        t0 = time.time()
        path = fetch_month(period, workdir)
        try:
            months[int(period[5:])] = aggregate_month(path, period)
        finally:
            path.unlink(missing_ok=True)
        logger.info("%s: %d heading cells in %.0fs", period,
                    len(months[int(period[5:])]), time.time() - t0)
    table = year_table(months)
    logger.info("%d: %d flows from %d months", year, len(table), len(months))
    return table


@dataclass
class _Run:
    """One invocation's collaborators and running totals."""
    args: argparse.Namespace
    graph: Graph
    log: EventLog | None
    listing: dict[str, str]
    stamps: dict[str, str]
    taxonomy: Taxonomy | None = None
    totals: dict[str, int] = field(default_factory=lambda: dict.fromkeys(
        ("emitted", "zeroed", "totals", "countries", "hs_codes", "checked",
         "mismatches"), 0))

    def sync_year(self, year: int, periods: list[str], workdir: Path) -> None:
        """Rebuild one year, emit what changed, check it, move the watermark."""
        table = _rebuild_year(year, periods, workdir)
        if self.log is not None:
            tax = emit_taxonomy(self.log, self.taxonomy,
                                set(table["reporter"]) | set(table["partner"]),
                                set(table["product"]))
            self.totals["countries"] += tax["countries"]
            self.totals["hs_codes"] += tax["hs_codes"]
        result = emit_year(self.log, None if self.args.full else self.graph, table,
                           year, totals_only=self.args.totals_only)
        self.totals["emitted"] += result.emitted
        self.totals["zeroed"] += result.zeroed
        self.totals["totals"] += result.totals_emitted
        logger.info("%d: %d flows, %d emitted (%d zeroed); %d totals, %d emitted",
                    year, result.flows, result.emitted, result.zeroed,
                    result.totals, result.totals_emitted)
        checked, bad = verify_against_api(table, year, int(periods[-1][5:]),
                                          self.args.verify)
        self.totals["checked"] += checked
        self.totals["mismatches"] += len(bad)
        for line in bad:
            logger.error("API disagrees: %s", line)
        if self.log is not None:
            # Per year, so a backfill killed midway resumes at the next year.
            self.stamps.update({p: self.listing[p] for p in periods})
            self.graph.save_watermark(self.stamps)


def _fetch_listing(since: str) -> dict[str, str]:
    """The listing of every directory holding months from ``since`` on; empty
    if any of them parses to nothing, so a changed page cannot quietly drop
    a decade."""
    directories = [CURRENT_DIR]
    if int(since[:4]) < CURRENT_FROM:
        directories.insert(0, HISTORICAL_DIR)
    out: dict[str, str] = {}
    for directory in directories:
        resp = get_with_retry(LISTING_URL.format(directory=directory),
                              timeout=httpx.Timeout(30.0, read=60.0))
        resp.raise_for_status()
        months = parse_listing(resp.text)
        if not months:
            logger.error("listing of %s parsed to nothing", directory)
            return {}
        out.update(months)
    return out


def main(argv=None) -> int:
    """CLI entry point; returns the process exit code."""
    global LAST_SUMMARY  # pylint: disable=global-statement
    args = _parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    listing = _fetch_listing(args.since)
    if not listing:
        logger.error("bulk listing parsed to nothing — page format changed?")
        return 1

    driver = GraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ.get("NEO4J_USER", "neo4j"), os.environ["NEO4J_PASSWORD"]))
    graph = Graph(driver)
    run = _Run(args=args, graph=graph, listing=listing, stamps=graph.watermark(),
               log=None if args.dry_run else EventLog.from_env())
    try:
        plan = months_to_rebuild(listing, run.stamps, args.since, args.force_years)
        logger.info("listing: %d months; rebuilding %s", len(listing),
                    {y: f"{p[0]}..{p[-1]}" for y, p in plan.items()} or "nothing")
        if plan:
            run.taxonomy = _load_taxonomy(graph)
        with tempfile.TemporaryDirectory(dir=args.workdir) as tmp:
            # Newest first: a backfill cut off by the job's deadline has
            # loaded the recent years, and the watermark resumes the rest.
            for year, periods in sorted(plan.items(), reverse=True):
                run.sync_year(year, periods, Path(tmp))
        loaded = sorted(p for p in run.stamps if p >= args.since)
        latest = loaded[-1] if loaded else None
        age = data_age_days(latest, _today()) if latest else None
        LAST_SUMMARY = (
            f"latest={latest} age_days={age} years={','.join(map(str, plan)) or '-'} "
            + " ".join(f"{k}={v}" for k, v in run.totals.items()))
        logger.info("Done: %s", LAST_SUMMARY)
        exit_code = 4 if run.totals["mismatches"] else 0
        if not args.dry_run and (age is None or age > args.max_data_age_days):
            logger.error("newest loaded month %s is %s days old (limit %d)",
                         latest, age, args.max_data_age_days)
            exit_code = 3
        return exit_code
    finally:
        driver.close()
        if run.log is not None:
            run.log.close()


if __name__ == "__main__":
    sys.exit(main())
