"""EU Tax Observatory CSVs as store observations (src.stats_etl.taxobs_source).

Pinned: each file's columns, only NUTS-0 countries kept under their store
code, empty values skipped, a file without a kept column failing loudly,
and the probe reading Last-Modified.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from src.stats_etl.taxobs_source import TAXOBS_DATASETS, TaxObsSource, parse_csv

OFFSHORE = TAXOBS_DATASETS["taxobs_offshore_wealth"]
PROFIT = TAXOBS_DATASETS["taxobs_profit_shifting"]
EFFECTIVE = TAXOBS_DATASETS["taxobs_effective_tax"]


def test_offshore_wealth_rows():
    text = ("iso3,year,indicator,value\n"
            "FRA,2022,total,554.83\n"
            "FRA,2022,total_attracted,\n"
            "GRC,2022,swiss,12.5\n"
            "USA,2022,total,1200\n")
    obs = list(parse_csv(text, OFFSHORE))
    assert [(o.geo_code, o.dimensions["indicator"], o.value) for o in obs] == [
        ("FR", "total", pytest.approx(554.83)), ("EL", "swiss", pytest.approx(12.5))]
    assert obs[0].time == datetime(2022, 1, 1, tzinfo=timezone.utc)


def test_profit_shifting_keeps_the_counterpart_and_both_kosovo_spellings():
    text = ("iso3,indicator,value,counterpart,year\n"
            "FRA,corp_tax_lost,0.209979966,World,2015\n"
            "KOS,tax_lost,0.01,EU_Havens,2016\n")
    first, kosovo = list(parse_csv(text, PROFIT))
    assert first.dimensions == {"indicator": "corp_tax_lost", "counterpart": "World"}
    assert kosovo.geo_code == "XK"


def test_effective_tax_rates():
    text = "﻿iso3,year,value,indicator\nXKX,2021,0.27,Corporate_tax_rate\n"
    (obs,) = list(parse_csv(text, EFFECTIVE))
    assert (obs.geo_code, obs.value) == ("XK", pytest.approx(0.27))


def test_a_file_without_a_kept_column_fails_loudly():
    with pytest.raises(ValueError, match="counterpart"):
        list(parse_csv("iso3,indicator,value,year\n", PROFIT))


def test_the_probe_reads_last_modified_and_the_sync_reads_the_file():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "HEAD":
            return httpx.Response(200, headers={
                "last-modified": "Mon, 26 Oct 2026 12:58:05 GMT"})
        return httpx.Response(200, text="iso3,year,indicator,value\nFRA,2022,total,1\n")

    src = TaxObsSource(http=httpx.Client(transport=httpx.MockTransport(handler)))
    meta = src.fetch_metadata("taxobs_offshore_wealth")
    assert meta.upstream_modified == datetime(2026, 10, 26, 12, 58, 5, tzinfo=timezone.utc)
    assert meta.dim_labels["indicator"]["swiss"] == "Held in Switzerland"
    (batch,) = list(src.iter_observations("taxobs_offshore_wealth"))
    assert batch[0].geo_code == "FR"
    assert calls == [("HEAD", "/data/dataset-offshore-financial.csv"),
                     ("GET", "/data/dataset-offshore-financial.csv")]
