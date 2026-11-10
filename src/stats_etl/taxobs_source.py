"""EU Tax Observatory: the Atlas of the Offshore World's country files.

    https://atlas-offshore-world.org/data/dataset-<name>.csv

Three datasets, one CSV each (``TAXOBS_DATASETS``), alpha-3 country codes:

- ``taxobs_offshore_wealth`` (dataset-offshore-financial.csv): financial
  wealth households hold offshore, by owning country, in USD billions,
  2001-2023. ``indicator`` is where it is held (``americ``, ``asian``,
  ``europe`` tax havens, ``swiss``) or ``total``; ``total_attracted`` is,
  for a financial centre, what it holds for everyone else.
- ``taxobs_profit_shifting`` (dataset-global-profit.csv): profits
  multinationals shift out of a country and the corporate tax that loses,
  2015-2023, by ``counterpart`` (``World``, ``EU_Havens``,
  ``Non_EU_Havens``). ``profits_shifted`` and ``tax_lost`` in USD
  billions, ``corp_tax_lost`` as a fraction of the corporate tax collected
  (0.21 is 21%); for a tax haven ``shifted_profits``, ``tax_won`` and
  ``corp_tax_gain`` are the other side.
- ``taxobs_effective_tax`` (dataset-effective-tax.csv): effective tax
  rates, revenue over the tax base in the national accounts, as fractions,
  1965-2021: ``Capital_tax_rate``, ``Labor_tax_rate``,
  ``Corporate_tax_rate`` and ``Total_tax_NDP`` (all taxes over net
  domestic product).

The files carry Last-Modified (the site's last deploy), which is what the
probe reads; a deploy without new data costs one reload of a small file.

Only the countries with a NUTS-0 code are kept (``countries.store_code``),
so each row reaches a :Country in the graph.

The Atlas publishes no licence for its data (checked 2026-11-10); it asks
to be cited, with a citation per dataset. Like WID.world, it is credited
in the dataset notes.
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

from .countries import store_code
from .eurostat_source import DatasetMetadata, Observation

logger = logging.getLogger(__name__)

DATA_BASE = "https://atlas-offshore-world.org/data"


@dataclass(frozen=True)
class TaxObsDataset:
    """One store dataset: its CSV file and the columns kept as dimensions."""

    label: str
    file: str
    dims: tuple[str, ...]
    labels: dict[str, str]


TAXOBS_DATASETS: dict[str, TaxObsDataset] = {
    "taxobs_offshore_wealth": TaxObsDataset(
        label="Offshore financial wealth by owning country "
              "(EU Tax Observatory)",
        file="dataset-offshore-financial.csv",
        dims=("indicator",),
        labels={"americ": "Held in American tax havens",
                "asian": "Held in Asian tax havens",
                "europe": "Held in European tax havens",
                "swiss": "Held in Switzerland",
                "total": "Total held offshore",
                "total_attracted": "Held here for other countries"},
    ),
    "taxobs_profit_shifting": TaxObsDataset(
        label="Profits shifted to tax havens and corporate tax lost "
              "(EU Tax Observatory)",
        file="dataset-global-profit.csv",
        dims=("indicator", "counterpart"),
        labels={"profits_shifted": "Profits shifted out",
                "tax_lost": "Corporate tax lost",
                "corp_tax_lost": "Corporate tax lost, share of collected",
                "shifted_profits": "Profits shifted in",
                "tax_won": "Corporate tax gained",
                "corp_tax_gain": "Corporate tax gained, share of collected"},
    ),
    "taxobs_effective_tax": TaxObsDataset(
        label="Effective tax rates on capital, labour and profits "
              "(EU Tax Observatory)",
        file="dataset-effective-tax.csv",
        dims=("indicator",),
        labels={"Capital_tax_rate": "Effective tax rate on capital",
                "Labor_tax_rate": "Effective tax rate on labour",
                "Corporate_tax_rate": "Effective tax rate on corporate profits",
                "Total_tax_NDP": "Tax revenue over net domestic product"},
    ),
}


def _spec(code: str) -> TaxObsDataset:
    try:
        return TAXOBS_DATASETS[code]
    except KeyError as exc:
        raise KeyError(f"{code} is not an EU Tax Observatory dataset") from exc


class TaxObsSource:
    """Same surface as EurostatSource, so the loader can sync either."""

    def __init__(self, http: httpx.Client | None = None) -> None:
        self._http = http or httpx.Client(
            timeout=120.0, follow_redirects=True,
            headers={"User-Agent": "fontem-stats/0.1"})

    def fetch_catalogue_updates(self) -> dict[str, date]:
        """No catalogue; the per-dataset probe decides."""
        return {}

    def _url(self, spec: TaxObsDataset) -> str:
        return f"{DATA_BASE}/{spec.file}"

    def fetch_metadata(self, code: str) -> DatasetMetadata:
        spec = _spec(code)
        resp = self._http.head(self._url(spec), timeout=60.0)
        resp.raise_for_status()
        return DatasetMetadata(
            code=code, label=spec.label,
            upstream_modified=parsedate_to_datetime(resp.headers["last-modified"]),
            dim_ids=list(spec.dims),
            dim_sizes=[len(spec.labels) if d == "indicator" else 0 for d in spec.dims],
            dim_labels={"indicator": dict(spec.labels)},
        )

    def iter_observations(
        self,
        code: str,
        batch_size: int = 5000,
        start_period: int | None = None,
    ) -> Iterator[list[Observation]]:
        """The whole file, in batches. ``start_period`` is ignored: each
        release is a new estimate of every year."""
        del start_period
        spec = _spec(code)
        url = self._url(spec)
        logger.info("%s: GET %s", code, url)
        resp = self._http.get(url, timeout=120.0)
        resp.raise_for_status()
        batch: list[Observation] = []
        for obs in parse_csv(resp.text, spec):
            batch.append(obs)
            if len(batch) >= batch_size:
                yield batch
                batch = []
        if batch:
            yield batch


def parse_csv(text: str, spec: TaxObsDataset) -> Iterator[Observation]:
    """One Atlas CSV as observations, for the countries the store keys.
    A file without the columns it must have fails loudly."""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    needed = {"iso3", "year", "value", *spec.dims}
    missing = needed - set(reader.fieldnames or ())
    if missing:
        raise ValueError(f"{spec.file} lacks {sorted(missing)}")
    for row in reader:
        value = (row["value"] or "").strip()
        geo = store_code(row["iso3"])
        if value in ("", "NA", "nodata") or geo is None:
            continue
        yield Observation(
            time=datetime(int(row["year"]), 1, 1, tzinfo=timezone.utc),
            geo_code=geo,
            dimensions={d: row[d] for d in spec.dims},
            value=float(value),
        )
