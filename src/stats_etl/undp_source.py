"""UNDP Human Development Report: the Human Development Index.

UNDP publishes every composite index of a report as one CSV, named after
the report, and links it from its downloads page:

    https://hdr.undp.org/data-center/documentation-and-downloads
    https://hdr.undp.org/sites/default/files/2026_HDR/HDR26_Composite_indices_complete_time_series.csv

One row per country (alpha-3 ``iso3``) and one column per indicator and
year: ``hdi_1990`` ... ``hdi_2025``, and ``hdi_rank_2025``, the country's
rank in the report's newest year. Rows whose ``iso3`` is not three letters
(``ZZK.WORLD``, ``ZZA.VHHD``) are UNDP's regional and development-group
aggregates, not countries.

One dataset, ``undp_hdi`` (``UNDP_DATASETS``): ``indicator`` ``hdi``, the
index (0 to 1) every year UNDP computes it, and ``hdi_rank``, the rank
among the countries of the report, for its newest year only.

Each report recomputes the whole series back to 1990 with revised data,
so a sync reloads the whole file (``start_period`` is ignored) and values
from two reports are never mixed. The probe reads the downloads page for
the newest report's file and that file's Last-Modified.

The 2026 file is not UTF-8 ("Türkiye" is one Latin-1 byte); it is read
as UTF-8 when it decodes as such, else as Windows-1252.

Only the countries with a NUTS-0 code are kept (``countries.store_code``),
so each row reaches a :Country in the graph.

Licence: Creative Commons Attribution 3.0 IGO, credited in the dataset
notes (checked 2026-12-07).
"""
from __future__ import annotations

import csv
import io
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from .countries import store_code
from .eurostat_source import DatasetMetadata, Observation

logger = logging.getLogger(__name__)

SITE = "https://hdr.undp.org"
DOWNLOADS_PAGE = f"{SITE}/data-center/documentation-and-downloads"

#: The composite-indices file of one report, as the downloads page links it.
_FILE = re.compile(
    r"(?:https://hdr\.undp\.org)?(/sites/default/files/(\d{4})_HDR/"
    r"HDR\d{2}_Composite_indices_complete_time_series\.csv)")

_HDI_YEAR = re.compile(r"^hdi_(\d{4})$")
_RANK_YEAR = re.compile(r"^hdi_rank_(\d{4})$")


@dataclass(frozen=True)
class UndpDataset:
    """One store dataset and the indicators it keeps."""

    label: str
    labels: dict[str, str]


UNDP_DATASETS: dict[str, UndpDataset] = {
    "undp_hdi": UndpDataset(
        label="Human Development Index (UNDP)",
        labels={"hdi": "Human Development Index (0 to 1)",
                "hdi_rank": "Rank in the Human Development Index"},
    ),
}


def _spec(code: str) -> UndpDataset:
    try:
        return UNDP_DATASETS[code]
    except KeyError as exc:
        raise KeyError(f"{code} is not a UNDP dataset") from exc


def newest_file(page: str) -> str:
    """The newest report's composite-indices CSV the downloads page links.
    A page that links none fails loudly: the site moved, not the data."""
    found = {m.group(1): int(m.group(2)) for m in _FILE.finditer(page)}
    if not found:
        raise ValueError(f"{DOWNLOADS_PAGE} links no composite-indices CSV")
    return SITE + max(found, key=found.__getitem__)


def _text(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


class UndpSource:
    """Same surface as EurostatSource, so the loader can sync either."""

    def __init__(self, http: httpx.Client | None = None) -> None:
        self._http = http or httpx.Client(
            timeout=120.0, follow_redirects=True,
            headers={"User-Agent": "fontem-stats/0.1"})

    def fetch_catalogue_updates(self) -> dict[str, date]:
        """No catalogue; the per-dataset probe decides."""
        return {}

    def _url(self) -> str:
        resp = self._http.get(DOWNLOADS_PAGE, timeout=60.0)
        resp.raise_for_status()
        return newest_file(resp.text)

    def fetch_metadata(self, code: str) -> DatasetMetadata:
        spec = _spec(code)
        url = self._url()
        resp = self._http.head(url, timeout=60.0)
        resp.raise_for_status()
        return DatasetMetadata(
            code=code, label=spec.label,
            upstream_modified=parsedate_to_datetime(resp.headers["last-modified"]),
            dim_ids=["indicator"],
            dim_sizes=[len(spec.labels)],
            dim_labels={"indicator": dict(spec.labels)},
        )

    def iter_observations(
        self,
        code: str,
        batch_size: int = 5000,
        start_period: int | None = None,
    ) -> Iterator[list[Observation]]:
        """The whole file, in batches. ``start_period`` is ignored: each
        report is a new estimate of every year."""
        del start_period
        _spec(code)
        url = self._url()
        logger.info("%s: GET %s", code, url)
        resp = self._http.get(url, timeout=120.0)
        resp.raise_for_status()
        batch: list[Observation] = []
        for obs in parse_csv(_text(resp.content)):
            batch.append(obs)
            if len(batch) >= batch_size:
                yield batch
                batch = []
        if batch:
            yield batch


def _at(year: str) -> datetime:
    return datetime(int(year), 1, 1, tzinfo=timezone.utc)


def _row_observations(geo: str, row: dict[str, str],
                      columns: dict[str, tuple[str, str]]) -> Iterator[Observation]:
    """One country's cells as observations: ``columns`` maps a column to
    its (indicator, year); an empty cell is no observation."""
    for column, (indicator, year) in columns.items():
        value = (row.get(column) or "").strip()
        if value in ("", "..", "NA"):
            continue
        yield Observation(time=_at(year), geo_code=geo,
                          dimensions={"indicator": indicator}, value=float(value))


def parse_csv(text: str) -> Iterator[Observation]:
    """The report's HDI and newest rank as observations, for the countries
    the store keys. A file without ``iso3`` or any ``hdi_<year>`` column
    fails loudly."""
    reader = csv.DictReader(io.StringIO(text))
    fields = reader.fieldnames or []
    columns = {c: ("hdi", m.group(1)) for c in fields if (m := _HDI_YEAR.match(c))}
    if "iso3" not in fields or not columns:
        raise ValueError("the HDR file lacks iso3 or hdi_<year> columns")
    columns.update({c: ("hdi_rank", m.group(1)) for c in fields if (m := _RANK_YEAR.match(c))})
    for row in reader:
        geo = store_code(row["iso3"]) if len(row["iso3"] or "") == 3 else None
        if geo is not None:
            yield from _row_observations(geo, row, columns)
