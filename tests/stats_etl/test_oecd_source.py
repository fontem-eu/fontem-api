"""OECD SDMX csvfile as store observations (src.stats_etl.oecd_source).

Pinned: only NUTS-0 countries kept and keyed by their store code (Greece
EL), values as published with UNIT_MULT as a dimension, missing values
skipped, a response without a kept column failing loudly, every country
asked for in one request, and the probe always reading as new.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src.stats_etl.countries import NUTS0_ALPHA3, store_code
from src.stats_etl.oecd_source import OECD_DATASETS, OecdSource, parse_csv

SPEC = OECD_DATASETS["oecd_tax_revenue"]
HEADER = ("DATAFLOW,REF_AREA,MEASURE,SECTOR,STANDARD_REVENUE,CTRY_SPECIFIC_REVENUE,"
          "UNIT_MEASURE,FREQ,TIME_PERIOD,OBS_VALUE,OBS_STATUS,UNIT_MULT,"
          "REVENUE_CODE,DECIMALS,CURRENCY")


def _row(**over):
    f = {"area": "FRA", "rev": "T_4210", "unit": "PT_B1GQ", "year": "2024",
         "value": "0.091587", "status": "A", "mult": "0", "cur": "_Z", **over}
    return (f"OECD.CTP.TPS:DSD_REV_COMP_GLOBAL@DF_RSGLOBAL(2.1),{f['area']},TAX_REV,"
            f"S13,{f['rev']},_T,{f['unit']},A,{f['year']},{f['value']},{f['status']},"
            f"{f['mult']},,6,{f['cur']}")


def _csv(*rows):
    return "\n".join([HEADER, *rows]) + "\n"


def test_a_row_becomes_an_observation_keyed_by_the_store_code():
    (obs,) = list(parse_csv(_csv(_row()), SPEC))
    assert obs.geo_code == "FR"
    assert obs.time == datetime(2024, 1, 1, tzinfo=timezone.utc)
    assert obs.value == pytest.approx(0.091587)
    assert obs.dimensions == {"sector": "S13", "standard_revenue": "T_4210",
                              "unit_measure": "PT_B1GQ", "currency": "_Z",
                              "unit_mult": "0"}
    assert obs.flags == ["A"]


def test_amounts_keep_their_unit_multiplier_and_currency():
    (obs,) = list(parse_csv(_csv(_row(unit="XDC", value="2717.5", mult="9", cur="EUR")),
                            SPEC))
    assert obs.value == pytest.approx(2717.5)
    assert obs.dimensions["unit_mult"] == "9"
    assert obs.dimensions["currency"] == "EUR"


def test_greece_is_stored_as_el():
    (obs,) = list(parse_csv(_csv(_row(area="GRC")), SPEC))
    assert obs.geo_code == "EL"


def test_countries_outside_nuts0_and_missing_values_are_skipped():
    assert not list(parse_csv(_csv(_row(area="USA"), _row(area="OECD"),
                                   _row(value=""), _row(value="NaN")), SPEC))


def test_a_response_without_a_kept_column_fails_loudly():
    with pytest.raises(ValueError, match="CURRENCY"):
        list(parse_csv(HEADER.replace(",CURRENCY", "") + "\n", SPEC))


def test_every_nuts0_country_is_asked_for_in_one_request():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, text=_csv(_row(), _row(area="DEU")))

    src = OecdSource(http=httpx.Client(transport=httpx.MockTransport(handler)))
    batches = list(src.iter_observations("oecd_tax_revenue", batch_size=1,
                                         start_period=2020))
    assert [b[0].geo_code for b in batches] == ["FR", "DE"]
    assert len(seen) == 1
    url = seen[0]
    areas = url.path.split("/")[-1].split(".")[0].split("+")
    assert sorted(areas) == sorted(NUTS0_ALPHA3.values())
    assert url.params["format"] == "csvfile"
    assert "startPeriod" not in url.params


def test_the_probe_always_reads_as_new():
    src = OecdSource(http=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(500))))
    meta = src.fetch_metadata("oecd_tax_revenue")
    assert datetime.now(timezone.utc) - meta.upstream_modified < timedelta(minutes=1)
    assert meta.dim_labels["standard_revenue"]["T_4210"].endswith("individuals")


def test_every_dimension_has_labels_for_atlas():
    meta = OecdSource(http=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(500)))).fetch_metadata("oecd_tax_revenue")
    for dim, size in zip(meta.dim_ids, meta.dim_sizes):
        assert size > 0, f"{dim} has no labels"
    assert meta.dim_labels["currency"]["DKK"] == "Danish krone"
    assert meta.dim_labels["currency"]["_Z"] == "Not applicable"
    assert meta.dim_labels["unit_mult"]["9"] == "Billions"


def test_store_codes_round_trip_and_kosovo_has_two_spellings():
    for code, alpha3 in NUTS0_ALPHA3.items():
        assert store_code(alpha3) == code
    assert store_code("kos") == "XK"
    assert store_code("XKX") == "XK"
    assert store_code("GBR") is None
    assert store_code("USA") is None
