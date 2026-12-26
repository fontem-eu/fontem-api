"""ECB Data Portal csvdata as store observations (src.stats_etl.ecb_source).

Pinned: the period encoding, values kept as published with UNIT_MULT as
a dimension (the ESCB reuse policy forbids modifying them), Greece as EL,
areas without data skipped, and the probe reading Last-Modified.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from src.stats_etl.ecb_source import ECB_DATASETS, EcbDataset, EcbSource, parse_csv, parse_period

HEADER = ("KEY,FREQ,REF_AREA,REF_SECTOR,ACCOUNT_ENTRY,STO,INSTR_ASSET,DWA_GRP,"
          "UNIT_MEASURE,VALUATION,TRANSFORMATION,TIME_PERIOD,OBS_VALUE,OBS_STATUS,UNIT_MULT")


def _row(**over):
    """One csvdata row; keyword arguments replace the defaults."""
    f = {"area": "FR", "grp": "T10", "unit": "PT", "period": "2026-Q1",
         "value": "54.64", "status": "E", "mult": "0", **over}
    return (f"DWA.Q.{f['area']}.S14._Z._Z.NWA.{f['grp']}.{f['unit']}.S.N,Q,{f['area']},"
            f"S14,_Z,_Z,NWA,{f['grp']},{f['unit']},S,N,{f['period']},{f['value']},"
            f"{f['status']},{f['mult']}")


def _csv(*rows):
    return "\n".join([HEADER, *rows]) + "\n"


def test_periods_land_on_the_first_day_they_cover():
    assert parse_period("2026-Q1") == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert parse_period("2026-Q4") == datetime(2026, 10, 1, tzinfo=timezone.utc)
    assert parse_period("2026-03") == datetime(2026, 3, 1, tzinfo=timezone.utc)
    assert parse_period("2026") == datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_values_are_kept_as_published_with_their_unit_multiplier():
    (obs,) = list(parse_csv(_csv(_row(unit="EUR", value="1234.5", mult="6")),
                            ECB_DATASETS["ecb_dwa"]))
    assert obs.value == pytest.approx(1234.5)
    assert obs.dimensions["unit_mult"] == "6"
    assert obs.dimensions["dwa_grp"] == "T10"
    assert obs.dimensions["unit_measure"] == "EUR"
    assert obs.flags == ["E"]


def test_greece_is_stored_as_el():
    (obs,) = list(parse_csv(_csv(_row(area="GR")), ECB_DATASETS["ecb_dwa"]))
    assert obs.geo_code == "EL"


def test_missing_values_are_skipped():
    assert not list(parse_csv(_csv(_row(value=""), _row(value="NaN")),
                              ECB_DATASETS["ecb_dwa"]))


def test_a_response_without_a_kept_dimension_fails_loudly():
    with pytest.raises(ValueError, match="lacks"):
        list(parse_csv("REF_AREA,TIME_PERIOD,OBS_VALUE\nFR,2026-Q1,1\n",
                       ECB_DATASETS["ecb_dwa"]))


def _client(responses, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        area = request.url.path.split("/")[-1].split(".")[1]
        status, text, headers = responses.get(area, (404, "No results found", {}))
        return httpx.Response(status, text=text, headers=headers)
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_the_probe_reads_the_flows_last_modified():
    http = _client({"FR": (200, _csv(_row()),
                           {"last-modified": "Mon, 24 Aug 2026 09:00:33 GMT"})})
    meta = EcbSource(http).fetch_metadata("ecb_dwa")
    assert meta.upstream_modified == datetime(2026, 8, 24, 9, 0, 33, tzinfo=timezone.utc)
    assert meta.dim_ids[-1] == "unit_mult"
    assert "dwa_grp" in meta.dim_ids


def test_every_area_is_fetched_and_one_without_data_is_skipped(monkeypatch):
    spec = EcbDataset(label="t", flow="DWA", key="Q.{area}.S14.......",
                      areas=("FR", "XX", "DE"), dims=ECB_DATASETS["ecb_dwa"].dims,
                      probe_key="Q.FR.S14._Z._Z.NWA.T10.PT.S.N")
    monkeypatch.setitem(ECB_DATASETS, "t_dwa", spec)
    seen = []
    http = _client({"FR": (200, _csv(_row(), _row(grp="T5")), {}),
                    "DE": (200, _csv(_row(area="DE")), {})}, seen)
    batches = list(EcbSource(http).iter_observations("t_dwa", batch_size=2,
                                                     start_period=2020))
    assert [len(b) for b in batches] == [2, 1]
    assert {o.geo_code for b in batches for o in b} == {"FR", "DE"}
    assert all(r.url.params["startPeriod"] == "2020" for r in seen)


def test_a_stalled_area_is_asked_again(monkeypatch):
    """One area's read timing out costs that area a retry, not the dataset."""
    monkeypatch.setattr("src.etl._http_retry.time.sleep", lambda _s: None)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            raise httpx.ReadTimeout("stalled", request=request)
        return httpx.Response(200, text=_csv(_row()))

    http = httpx.Client(transport=httpx.MockTransport(handler))
    source = EcbSource(http)
    spec = EcbDataset(label="t", flow="DWA", key="Q.{area}.S14.......", areas=("FR",),
                      dims=ECB_DATASETS["ecb_dwa"].dims, probe_key="x")
    monkeypatch.setitem(ECB_DATASETS, "t_dwa", spec)
    (batch,) = list(source.iter_observations("t_dwa"))
    assert len(batch) == 1
    assert len(calls) == 2


def test_a_server_error_is_asked_again_and_a_404_is_not(monkeypatch):
    monkeypatch.setattr("src.etl._http_retry.time.sleep", lambda _s: None)
    calls = []

    def handler(request):
        area = request.url.path.split("/")[-1].split(".")[1]
        calls.append(area)
        if area == "SK" and calls.count("SK") == 1:
            return httpx.Response(502, text="Bad Gateway")
        if area == "XX":
            return httpx.Response(404, text="No results found")
        return httpx.Response(200, text=_csv(_row(area=area)))

    spec = EcbDataset(label="t", flow="DWA", key="Q.{area}.S14.......", areas=("XX", "SK"),
                      dims=ECB_DATASETS["ecb_dwa"].dims, probe_key="x")
    monkeypatch.setitem(ECB_DATASETS, "t_dwa", spec)
    source = EcbSource(httpx.Client(transport=httpx.MockTransport(handler)))
    (batch,) = list(source.iter_observations("t_dwa"))
    assert [o.geo_code for o in batch] == ["SK"]
    assert calls == ["XX", "SK", "SK"]


def test_an_area_that_keeps_stalling_fails_the_sync(monkeypatch):
    monkeypatch.setattr("src.etl._http_retry.time.sleep", lambda _s: None)

    def handler(request):
        raise httpx.ReadTimeout("stalled", request=request)

    spec = EcbDataset(label="t", flow="DWA", key="Q.{area}.S14.......", areas=("FR",),
                      dims=ECB_DATASETS["ecb_dwa"].dims, probe_key="x")
    monkeypatch.setitem(ECB_DATASETS, "t_dwa", spec)
    source = EcbSource(httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(httpx.ReadTimeout):
        list(source.iter_observations("t_dwa"))


def test_an_unknown_dataset_is_refused():
    source = EcbSource(_client({}))
    with pytest.raises(KeyError, match="not an ECB dataset"):
        source.fetch_metadata("nama_10_gdp")
