"""OECD Data Explorer (SDMX REST): tax revenue by tax, Global Revenue Statistics.

    https://sdmx.oecd.org/public/rest/data/{FLOW}/{KEY}?format=csvfile

``oecd_tax_revenue`` is the comparative tables of Revenue Statistics
(flow DSD_REV_COMP_GLOBAL@DF_RSGLOBAL), narrowed to what a wealth-tax
question needs: total tax revenue and the property taxes (OECD 4000),
split into recurrent taxes on immovable property (4100), recurrent taxes
on net wealth (4200: 4210 individuals, 4220 corporations) and estate,
inheritance and gift taxes (4300). Each as a share of GDP (PT_B1GQ), a
share of the sector's total tax revenue (PT_OTR_SECTOR), in national
currency (XDC) and in US dollars (USD), for general government (S13)
and its subsectors (S1311 central, S1312 state, S1313 local, S1314
social security, S1315 supranational). Yearly from 1990.

Read 4210 before calling anything a wealth tax on people. In the 2026-11
data only Spain and France (its real-estate wealth tax, IFI) among the
member states report revenue under 4210 for 2023-24, with Switzerland
and Norway outside the EU. More member states report something under
4200, but it is a levy on companies (4220: Luxembourg 2.8% of GDP,
Belgium, Germany, Italy, Slovenia) or not split (Greece, Hungary).
Denmark (1996), Austria (2000), Finland (2005), Sweden (2006) and the
Netherlands (2013) last reported any.

Only the countries with a NUTS-0 code are kept (``countries.NUTS0_ALPHA3``):
the store keys a country that way, and the graph links it there. Cyprus
is not in this flow (2026-11). What the OECD does not publish is absent
from the store, not zero.

The service sends a Last-Modified that is a bare date and does not move
when a year is added, so it says nothing about freshness. Every sync
fetches the whole flow again (one request, about 15 MB) and upserts it:
a revision to any year lands the same week.

Licence: CC BY 4.0, the OECD's default under its open-by-default policy
since 1 July 2024: credit the OECD and say if it was changed. Values are
stored as published, with UNIT_MULT as a dimension.
"""
from __future__ import annotations

import csv
import io
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timezone

import httpx

from src.etl._http_retry import call_with_retry

from .countries import NUTS0_ALPHA3, store_code
from .eurostat_source import DatasetMetadata, Observation

logger = logging.getLogger(__name__)

API_BASE = "https://sdmx.oecd.org/public/rest/data"

#: The whole flow answers in about a minute; a stalled read is cut off
#: and asked again.
READ_TIMEOUT = 300.0
ATTEMPTS = 3

DIMENSION_LABELS = {
    "standard_revenue": {
        "_T": "Total tax revenue",
        "T_4000": "Taxes on property",
        "T_4100": "Recurrent taxes on immovable property",
        "T_4200": "Recurrent taxes on net wealth",
        "T_4210": "Recurrent taxes on net wealth: individuals",
        "T_4220": "Recurrent taxes on net wealth: corporations",
        "T_4300": "Estate, inheritance and gift taxes",
    },
    "sector": {
        "S13": "General government",
        "S1311": "Central government",
        "S1312": "State government",
        "S1313": "Local government",
        "S1314": "Social security funds",
        "S1315": "Supranational (EU)",
    },
    "unit_measure": {
        "PT_B1GQ": "Percentage of GDP",
        "PT_OTR_SECTOR": "Percentage of the sector's total tax revenue",
        "XDC": "National currency",
        "USD": "US dollars",
    },
    # The currency an amount is in: the country's own under XDC, `_Z` for a
    # share or a US-dollar figure. The codes the flow returned for the
    # NUTS-0 countries in 2026-11; a new one shows as its bare code.
    "currency": {
        "_Z": "Not applicable",
        "EUR": "Euro",
        "BGN": "Bulgarian lev",
        "CZK": "Czech koruna",
        "DKK": "Danish krone",
        "HUF": "Hungarian forint",
        "PLN": "Polish złoty",
        "RON": "Romanian leu",
        "SEK": "Swedish krona",
        "CHF": "Swiss franc",
        "ISK": "Icelandic króna",
        "NOK": "Norwegian krone",
        "TRY": "Turkish lira",
    },
    # Amounts are value × 10^unit_mult: 9 for both currency measures, 0 for
    # the shares.
    "unit_mult": {
        "0": "Units",
        "3": "Thousands",
        "6": "Millions",
        "9": "Billions",
    },
}


@dataclass(frozen=True)
class OecdDataset:
    """One store dataset: an SDMX flow, a key with an {areas} slot, and the
    columns kept as store dimensions."""

    label: str
    flow: str
    key: str
    dims: tuple[str, ...]


OECD_DATASETS: dict[str, OecdDataset] = {
    "oecd_tax_revenue": OecdDataset(
        label="Tax revenue: total, property and net-wealth taxes "
              "(OECD Global Revenue Statistics)",
        flow="OECD.CTP.TPS,DSD_REV_COMP_GLOBAL@DF_RSGLOBAL,2.1",
        # REF_AREA.MEASURE.SECTOR.STANDARD_REVENUE.CTRY_SPECIFIC_REVENUE.
        # UNIT_MEASURE.FREQ (empty = every value)
        key=("{areas}.TAX_REV..T_4000+T_4100+T_4200+T_4210+T_4220+T_4300+_T"
             "._T..A"),
        dims=("SECTOR", "STANDARD_REVENUE", "UNIT_MEASURE", "CURRENCY"),
    ),
}


def _spec(code: str) -> OecdDataset:
    try:
        return OECD_DATASETS[code]
    except KeyError as exc:
        raise KeyError(f"{code} is not an OECD dataset") from exc


class OecdSource:
    """Same surface as EurostatSource, so the loader can sync either."""

    def __init__(self, http: httpx.Client | None = None) -> None:
        self._http = http or httpx.Client(
            timeout=READ_TIMEOUT, headers={"User-Agent": "fontem-stats/0.1"})

    def fetch_catalogue_updates(self) -> dict[str, date]:
        """No catalogue; the per-dataset probe decides."""
        return {}

    def fetch_metadata(self, code: str) -> DatasetMetadata:
        """No usable freshness signal (see the module docstring): upstream
        always reads as new, so every sync reloads the flow."""
        spec = _spec(code)
        dims = [d.lower() for d in spec.dims] + ["unit_mult"]
        return DatasetMetadata(
            code=code, label=spec.label,
            upstream_modified=datetime.now(timezone.utc),
            dim_ids=dims,
            dim_sizes=[len(DIMENSION_LABELS.get(d, {})) for d in dims],
            dim_labels={d: dict(labels) for d, labels in DIMENSION_LABELS.items()},
        )

    def _url(self, spec: OecdDataset) -> str:
        areas = "+".join(sorted(NUTS0_ALPHA3.values()))
        return f"{API_BASE}/{spec.flow}/{spec.key.format(areas=areas)}"

    def _get(self, url: str) -> httpx.Response:
        resp = self._http.get(
            url, timeout=READ_TIMEOUT,
            params={"dimensionAtObservation": "AllDimensions",
                    "format": "csvfile"})
        resp.raise_for_status()
        return resp

    def iter_observations(
        self,
        code: str,
        batch_size: int = 5000,
        start_period: int | None = None,
    ) -> Iterator[list[Observation]]:
        """The whole flow, in batches. ``start_period`` is ignored: the
        reload is what catches revised years (see the module docstring)."""
        del start_period
        spec = _spec(code)
        url = self._url(spec)
        logger.info("%s: GET %s", code, url)
        resp = call_with_retry(lambda: self._get(url), max_attempts=ATTEMPTS,
                               retry_on=(httpx.TransportError, httpx.HTTPStatusError))
        batch: list[Observation] = []
        for obs in parse_csv(resp.text, spec):
            batch.append(obs)
            if len(batch) >= batch_size:
                yield batch
                batch = []
        if batch:
            yield batch


def parse_csv(text: str, spec: OecdDataset) -> Iterator[Observation]:
    """The rows of one SDMX csvfile response as observations, for the
    countries the store keys. A response without the columns it must
    have fails loudly."""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    needed = {"REF_AREA", "TIME_PERIOD", "OBS_VALUE", *spec.dims}
    missing = needed - set(reader.fieldnames or ())
    if missing:
        raise ValueError(f"OECD {spec.flow} response lacks {sorted(missing)}")
    for row in reader:
        value = row["OBS_VALUE"]
        geo = store_code(row["REF_AREA"])
        if value in ("", "NaN") or geo is None:
            continue
        dims = {d.lower(): row[d] or "_Z" for d in spec.dims}
        dims["unit_mult"] = row.get("UNIT_MULT") or "0"
        status = row.get("OBS_STATUS")
        yield Observation(
            time=datetime(int(row["TIME_PERIOD"][:4]), 1, 1, tzinfo=timezone.utc),
            geo_code=geo,
            dimensions=dims,
            value=float(value),
            flags=[status] if status else None,
        )
