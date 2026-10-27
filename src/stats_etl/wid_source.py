"""WID.world bulk files: the wealth distribution of every EU member state.

WID publishes one semicolon-separated file per area:

    https://wid.world/bulk_download/WID_data_FR.csv

    country;variable;percentile;year;value;age;pop;data_quality
    FR;shwealj992;p99p100;2024;0.2768;992;j;

A variable code is a type letter and a five-letter concept (together the
six-letter code, ``shweal``), a population unit and an age group. The
files of 2026-10-15 write the unit before the age (``shwealj992``); WID's
README, codes dictionary and R package write the age first
(``shweal992j``). Both are accepted.

Two datasets come from these files (``WID_DATASETS``):

- ``wid_hweal_dist``: net personal wealth (``hweal``) of adults aged 20+
  with couples' wealth split equally (``j992``): the threshold, share and
  average of every percentile group WID publishes, down to the top
  0.001%, and the inverted Pareto-Lorenz coefficient. Groups read
  ``pXpY``: ``p99p100`` is the top 1%; a threshold ``tp99.9p100`` is the
  wealth at which the top 0.1% starts.
- ``wid_macro``: what turns the distribution into people and euros: the
  adult population, aggregate and average household wealth, the price
  index and the exchange rates to the euro.

Amounts are in local currency at constant prices of WID's base year
(``inyixx`` is 1 in that year), not in euros: ``wid_macro`` carries the
conversion. Greece is GR at WID and EL in the store, like Eurostat.

WID publishes no licence for its data (checked 2026-10-27). The owner
decided to publish it, credited to WID.world in the dataset notes.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from .eurostat_source import DatasetMetadata, Observation

logger = logging.getLogger(__name__)

BULK_BASE = "https://wid.world/bulk_download"

# WID's area codes for the EU-27 (ISO 3166-1 alpha-2).
EU27 = ("AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES", "FI", "FR",
        "GR", "HR", "HU", "IE", "IT", "LT", "LU", "LV", "MT", "NL", "PL",
        "PT", "RO", "SE", "SI", "SK")

# Where WID's code differs from the store's (Eurostat's) country code.
GEO_TO_STORE = {"GR": "EL"}

_VARIABLE = re.compile(r"([a-z]{6})(?:([a-z])(\d{3})|(\d{3})([a-z]))")

# Human labels for the six-letter codes this module loads.
SERIES_LABELS = {
    "thweal": "Net personal wealth: threshold of the group",
    "shweal": "Net personal wealth: share of the group",
    "ahweal": "Net personal wealth: average",
    "bhweal": "Net personal wealth: inverted Pareto-Lorenz coefficient",
    "mhweal": "Net personal wealth: total",
    "npopul": "Population",
    "inyixx": "National income price index (1 in the base year)",
    "xlceux": "Exchange rate: local currency per euro (market)",
    "xlceup": "Exchange rate: local currency per euro (PPP)",
}


@dataclass(frozen=True)
class WidDataset:
    """One store dataset: which (six-letter code, unit, age) series it keeps."""

    label: str
    series: frozenset[tuple[str, str, str]]


WID_DATASETS: dict[str, WidDataset] = {
    "wid_hweal_dist": WidDataset(
        label="Net personal wealth distribution per adult (WID.world)",
        series=frozenset({
            ("thweal", "j", "992"), ("shweal", "j", "992"),
            ("ahweal", "j", "992"), ("bhweal", "j", "992"),
        }),
    ),
    "wid_macro": WidDataset(
        label="Adults, household wealth, prices and euro rates (WID.world)",
        series=frozenset({
            ("npopul", "i", "992"), ("mhweal", "i", "999"),
            ("ahweal", "i", "992"), ("inyixx", "i", "999"),
            ("xlceux", "i", "999"), ("xlceup", "i", "999"),
        }),
    ),
}

DIM_IDS = ["series", "percentile", "pop", "age"]


def parse_variable(code: str) -> tuple[str, str, str] | None:
    """``shwealj992`` or ``shweal992j`` → ``("shweal", "j", "992")``;
    None for anything else."""
    match = _VARIABLE.fullmatch(code)
    if match is None:
        return None
    six, pop_first, age_second, age_first, pop_second = match.groups()
    if pop_first is not None:
        return six, pop_first, age_second
    return six, pop_second, age_first


def _spec(code: str) -> WidDataset:
    try:
        return WID_DATASETS[code]
    except KeyError as exc:
        raise KeyError(f"{code} is not a WID dataset") from exc


class WidSource:
    """Same surface as EurostatSource, so the loader can sync either."""

    def __init__(self, http: httpx.Client | None = None,
                 areas: tuple[str, ...] = EU27) -> None:
        self._http = http or httpx.Client(
            timeout=120.0, headers={"User-Agent": "fontem-stats/0.1"})
        self._areas = areas

    def fetch_catalogue_updates(self) -> dict[str, date]:
        """WID has no catalogue; every dataset goes to the per-dataset probe."""
        return {}

    def _url(self, area: str) -> str:
        return f"{BULK_BASE}/WID_data_{area}.csv"

    def fetch_metadata(self, code: str) -> DatasetMetadata:
        """Upstream is as new as the newest of the area files (one HEAD
        each). A file that will not answer fails the probe: the loader then
        syncs without advancing the watermark rather than skip a release."""
        spec = _spec(code)
        newest: datetime | None = None
        for area in self._areas:
            resp = self._http.head(self._url(area), timeout=60.0)
            resp.raise_for_status()
            stamp = parsedate_to_datetime(resp.headers["last-modified"])
            newest = stamp if newest is None else max(newest, stamp)
        sixes = sorted({s for s, _, _ in spec.series})
        return DatasetMetadata(
            code=code, label=spec.label,
            upstream_modified=newest or datetime.fromtimestamp(0, tz=timezone.utc),
            dim_ids=list(DIM_IDS),
            dim_sizes=[len(sixes), 0, len({p for _, p, _ in spec.series}),
                       len({a for _, _, a in spec.series})],
            dim_labels={"series": {s: SERIES_LABELS.get(s, s) for s in sixes}},
        )

    def iter_observations(
        self,
        code: str,
        batch_size: int = 5000,
        start_period: int | None = None,
    ) -> Iterator[list[Observation]]:
        """Every kept series of every area, in batches.

        ``start_period`` is ignored: a WID release revises the whole
        history (methods and price base change), so a partial reload would
        mix two releases. The files are small enough (France, the largest
        in the EU, is 69 MB) to fetch whole; like the Eurostat source, a
        plain GET with a total deadline rather than a stream."""
        del start_period
        spec = _spec(code)
        batch: list[Observation] = []
        for area in self._areas:
            logger.info("%s: GET %s", code, self._url(area))
            resp = self._http.get(self._url(area), timeout=600.0)
            resp.raise_for_status()
            for obs in parse_rows(resp.text.splitlines(), spec):
                batch.append(obs)
                if len(batch) >= batch_size:
                    yield batch
                    batch = []
        if batch:
            yield batch


def parse_rows(lines: Iterator[str] | list[str],
               spec: WidDataset) -> Iterator[Observation]:
    """The rows of one bulk file that ``spec`` keeps, as observations.

    The header is recognised by name, so a missing or reordered column
    fails loudly instead of loading misplaced values."""
    rows = iter(lines)
    header = next(rows, "").lstrip("﻿").strip().split(";")
    try:
        col = {name: header.index(name)
               for name in ("country", "variable", "percentile", "year", "value")}
    except ValueError as exc:
        raise ValueError(f"unexpected WID header: {header}") from exc
    if "data_quality" in header:
        col["data_quality"] = header.index("data_quality")
    for raw in rows:
        fields = raw.rstrip("\r\n").split(";")
        if len(fields) < len(header):
            continue
        obs = _observation(fields, col, spec)
        if obs is not None:
            yield obs


def _observation(fields: list[str], col: dict[str, int],
                 spec: WidDataset) -> Observation | None:
    """One split row as an observation, or None when `spec` does not keep
    its series or it carries no value."""
    parsed = parse_variable(fields[col["variable"]])
    if parsed is None or parsed not in spec.series:
        return None
    value = fields[col["value"]]
    if value in ("", "NA"):
        return None
    six, pop, age = parsed
    area = fields[col["country"]]
    quality = fields[col["data_quality"]] if "data_quality" in col else ""
    return Observation(
        time=datetime(int(fields[col["year"]]), 1, 1, tzinfo=timezone.utc),
        geo_code=GEO_TO_STORE.get(area, area),
        dimensions={"series": six, "percentile": fields[col["percentile"]],
                    "pop": pop, "age": age},
        value=float(value),
        flags=[f"quality:{quality}"] if quality else None,
    )
