"""ECB Data Portal (SDMX REST): the ECB's distributional wealth accounts.

    https://data-api.ecb.europa.eu/service/data/{FLOW}/{KEY}?format=csvdata

One CSV row per observation, with the series key split into its
dimensions, TIME_PERIOD, OBS_VALUE, OBS_STATUS and UNIT_MULT (the power
of ten the value is expressed in: 6 for EUR millions). Responses carry a
Last-Modified header, which is what the freshness probe reads.

``ecb_dwa`` (flow DWA, experimental statistics) is household (S14) net
wealth and its components by wealth group: deciles D1-D10, quintiles,
bottom 50% (B50), top 10% (T10) and top 5% (T5), as shares (PT),
amounts (EUR, EUR millions), per-household means (EUR_R_NH) and
thresholds (EUR_T), plus the Gini (GI). T5 and T10 exist as shares only.
The unit is the household. Quarterly from 2009Q1, about five months
after each quarter.

Only member states are loaded. The euro-area aggregates (I9, I10) would
read as a country or a NUTS-2 region in the store and are sums of the
countries anyway. Greece is GR at the ECB and EL in the store.

Reuse (ESCB statistics policy): free, commercial included, citing "Source:
ECB statistics" and without modifying the statistics. Values are stored
as published, with UNIT_MULT as a dimension rather than applied.
"""
from __future__ import annotations

import csv
import io
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from src.etl._http_retry import call_with_retry

from .eurostat_source import DatasetMetadata, Observation

logger = logging.getLogger(__name__)

API_BASE = "https://data-api.ecb.europa.eu/service/data"

GEO_TO_STORE = {"GR": "EL"}

#: An area's whole history answers in seconds. The API has also stalled
#: mid-response for ten minutes (Portugal) and answered 502 (Slovakia), both
#: on 2026-10-28, each costing the whole dataset its sync. A stalled read is
#: cut off sooner, and a stall or a 5xx asks that area again.
AREA_READ_TIMEOUT = 120.0
AREA_ATTEMPTS = 3

# Member states the DWA covers (2026-10: the euro area plus Hungary).
DWA_AREAS = ("AT", "BE", "CY", "DE", "EE", "ES", "FI", "FR", "GR", "HR",
             "HU", "IE", "IT", "LT", "LU", "LV", "MT", "NL", "PT", "SI", "SK")


@dataclass(frozen=True)
class EcbDataset:
    """One store dataset: an SDMX flow, a key with an {area} slot, the areas
    to fetch, the key dimensions kept as store dimensions, and a small key
    whose Last-Modified answers "has the flow been republished?"."""

    label: str
    flow: str
    key: str
    areas: tuple[str, ...]
    dims: tuple[str, ...]
    probe_key: str


ECB_DATASETS: dict[str, EcbDataset] = {
    "ecb_dwa": EcbDataset(
        label="Household net wealth by wealth group (ECB distributional "
              "wealth accounts)",
        flow="DWA",
        # FREQ.REF_AREA.REF_SECTOR.ACCOUNT_ENTRY.STO.INSTR_ASSET.DWA_GRP.
        # UNIT_MEASURE.VALUATION.TRANSFORMATION
        key="Q.{area}.S14.......",
        areas=DWA_AREAS,
        dims=("REF_SECTOR", "ACCOUNT_ENTRY", "STO", "INSTR_ASSET", "DWA_GRP",
              "UNIT_MEASURE", "VALUATION", "TRANSFORMATION"),
        probe_key="Q.FR.S14._Z._Z.NWA.T10.PT.S.N",
    ),
}


def _spec(code: str) -> EcbDataset:
    try:
        return ECB_DATASETS[code]
    except KeyError as exc:
        raise KeyError(f"{code} is not an ECB dataset") from exc


def parse_period(period: str) -> datetime:
    """``2026-Q1`` → 1 Jan 2026, ``2026-Q2`` → 1 Apr; ``2026-03`` → 1 Mar;
    ``2026`` → 1 Jan."""
    if "-Q" in period:
        year, quarter = period.split("-Q")
        return datetime(int(year), 3 * int(quarter) - 2, 1, tzinfo=timezone.utc)
    if "-" in period:
        year, month = period.split("-")[:2]
        return datetime(int(year), int(month), 1, tzinfo=timezone.utc)
    return datetime(int(period), 1, 1, tzinfo=timezone.utc)


class EcbSource:
    """Same surface as EurostatSource, so the loader can sync either."""

    def __init__(self, http: httpx.Client | None = None) -> None:
        self._http = http or httpx.Client(
            timeout=120.0, headers={"User-Agent": "fontem-stats/0.1"})

    def fetch_catalogue_updates(self) -> dict[str, date]:
        """No catalogue; the per-dataset probe decides."""
        return {}

    def fetch_metadata(self, code: str) -> DatasetMetadata:
        spec = _spec(code)
        resp = self._http.get(f"{API_BASE}/{spec.flow}/{spec.probe_key}",
                              params={"format": "csvdata", "lastNObservations": "1"},
                              timeout=60.0)
        resp.raise_for_status()
        return DatasetMetadata(
            code=code, label=spec.label,
            upstream_modified=parsedate_to_datetime(resp.headers["last-modified"]),
            dim_ids=[d.lower() for d in spec.dims] + ["unit_mult"],
            dim_sizes=[0] * (len(spec.dims) + 1),
            dim_labels={},
        )

    def _get_area(self, url: str, params: dict[str, str]) -> httpx.Response:
        """One area's GET; a 5xx raises so the caller asks again, anything
        else (a 404 included) is the caller's to read."""
        resp = self._http.get(url, params=params, timeout=AREA_READ_TIMEOUT)
        if resp.status_code >= 500:
            resp.raise_for_status()
        return resp

    def iter_observations(
        self,
        code: str,
        batch_size: int = 5000,
        start_period: int | None = None,
    ) -> Iterator[list[Observation]]:
        """Every series of every area, in batches. ``start_period`` becomes
        SDMX ``startPeriod``. An area the flow has no data for answers 404
        ("No results found") and is skipped. A transport failure (a stalled
        read, a dropped connection) or a 5xx is retried for that area alone."""
        spec = _spec(code)
        params = {"format": "csvdata"}
        if start_period is not None:
            params["startPeriod"] = str(start_period)
        batch: list[Observation] = []
        for area in spec.areas:
            url = f"{API_BASE}/{spec.flow}/{spec.key.format(area=area)}"
            logger.info("%s: GET %s", code, url)
            resp = call_with_retry(lambda url=url: self._get_area(url, params),
                                   max_attempts=AREA_ATTEMPTS,
                                   retry_on=(httpx.TransportError, httpx.HTTPStatusError))
            if resp.status_code == 404:
                logger.info("%s: no data for %s", code, area)
                continue
            resp.raise_for_status()
            for obs in parse_csv(resp.text, spec):
                batch.append(obs)
                if len(batch) >= batch_size:
                    yield batch
                    batch = []
        if batch:
            yield batch


def parse_csv(text: str, spec: EcbDataset) -> Iterator[Observation]:
    """The rows of one SDMX csvdata response as observations. A response
    without the columns it must have fails loudly."""
    reader = csv.DictReader(io.StringIO(text))
    needed = {"REF_AREA", "TIME_PERIOD", "OBS_VALUE", *spec.dims}
    missing = needed - set(reader.fieldnames or ())
    if missing:
        raise ValueError(f"ECB {spec.flow} response lacks {sorted(missing)}")
    for row in reader:
        value = row["OBS_VALUE"]
        if value in ("", "NaN"):
            continue
        area = row["REF_AREA"]
        dims = {d.lower(): row[d] for d in spec.dims}
        dims["unit_mult"] = row.get("UNIT_MULT") or "0"
        status = row.get("OBS_STATUS")
        yield Observation(
            time=parse_period(row["TIME_PERIOD"]),
            geo_code=GEO_TO_STORE.get(area, area),
            dimensions=dims,
            value=float(value),
            flags=[status] if status else None,
        )
