"""WID.world bulk files as store observations (src.stats_etl.wid_source).

What is pinned is what the wealth-tax calculator will rely on: which
series are kept, how both of WID's variable-code orders are read, the
Greece code, that a release is fetched whole, and that the freshness
probe never invents a newer upstream than WID reports.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from src.stats_etl.wid_source import (
    WID_DATASETS, WidSource, parse_rows, parse_variable,
)

HEADER = "country;variable;percentile;year;value;age;pop;data_quality"


def _file(*rows: str) -> list[str]:
    return [HEADER, *rows]


def test_both_variable_code_orders_are_read():
    assert parse_variable("shwealj992") == ("shweal", "j", "992")
    assert parse_variable("shweal992j") == ("shweal", "j", "992")


def test_anything_else_is_not_a_variable():
    assert parse_variable("shweal") is None
    assert parse_variable("shwealj99") is None


def test_only_the_kept_series_become_observations():
    rows = _file(
        "FR;shwealj992;p99p100;2024;0.2768;992;j;",
        "FR;shwealj999;p99p100;2024;0.29;999;j;",      # all ages: not kept
        "FR;sptincj992;p99p100;2024;0.12;992;j;",      # income: not kept
        "FR;thwealj992;p99.9p100;2024;12000000;992;j;",
    )
    obs = list(parse_rows(rows, WID_DATASETS["wid_hweal_dist"]))
    assert [(o.dimensions["series"], o.dimensions["percentile"]) for o in obs] == [
        ("shweal", "p99p100"), ("thweal", "p99.9p100")]
    assert obs[0].value == pytest.approx(0.2768)
    assert obs[0].time == datetime(2024, 1, 1, tzinfo=timezone.utc)
    assert obs[0].dimensions == {"series": "shweal", "percentile": "p99p100",
                                 "pop": "j", "age": "992"}


def test_greece_is_stored_as_el_like_eurostat():
    obs = list(parse_rows(_file("GR;ahwealj992;p0p100;2024;90000;992;j;"),
                          WID_DATASETS["wid_hweal_dist"]))
    assert obs[0].geo_code == "EL"


def test_wids_quality_grade_travels_as_a_flag():
    obs = list(parse_rows(_file("FR;npopuli992;p0p100;2024;53000000;992;i;5"),
                          WID_DATASETS["wid_macro"]))
    assert obs[0].flags == ["quality:5"]


def test_empty_and_short_rows_are_skipped():
    obs = list(parse_rows(_file("FR;shwealj992;p99p100;2024;;992;j;", "FR;short"),
                          WID_DATASETS["wid_hweal_dist"]))
    assert not obs


def test_a_changed_header_fails_loudly():
    with pytest.raises(ValueError, match="unexpected WID header"):
        list(parse_rows(["country;variable;year;value"],
                        WID_DATASETS["wid_hweal_dist"]))


def _client(files: dict[str, str], modified: dict[str, str]):
    def handler(request: httpx.Request) -> httpx.Response:
        area = request.url.path.rsplit("_", 1)[-1].removesuffix(".csv")
        if area not in files:
            return httpx.Response(404)
        if request.method == "HEAD":
            return httpx.Response(200, headers={"last-modified": modified[area]})
        return httpx.Response(200, text=files[area])
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_the_probe_reports_the_newest_area_file():
    http = _client({"FR": "", "DE": ""}, {
        "FR": "Thu, 15 Oct 2026 15:56:11 GMT",
        "DE": "Wed, 14 Oct 2026 10:00:00 GMT",
    })
    meta = WidSource(http, areas=("FR", "DE")).fetch_metadata("wid_hweal_dist")
    assert meta.upstream_modified == datetime(2026, 10, 15, 15, 56, 11, tzinfo=timezone.utc)
    assert meta.dim_ids == ["series", "percentile", "pop", "age"]
    assert set(meta.dim_labels["series"]) == {"thweal", "shweal", "ahweal", "bhweal"}


def test_a_missing_area_file_fails_the_probe_rather_than_skip_a_release():
    http = _client({"FR": ""}, {"FR": "Thu, 15 Oct 2026 15:56:11 GMT"})
    source = WidSource(http, areas=("FR", "DE"))
    with pytest.raises(httpx.HTTPStatusError):
        source.fetch_metadata("wid_macro")


def test_every_area_is_fetched_whole_whatever_the_start_period():
    files = {
        "FR": "\n".join(_file("FR;shwealj992;p99p100;1995;0.25;992;j;",
                              "FR;shwealj992;p99p100;2024;0.27;992;j;")),
        "DE": "\n".join(_file("DE;shwealj992;p99p100;2024;0.29;992;j;")),
    }
    source = WidSource(_client(files, {}), areas=("FR", "DE"))
    batches = list(source.iter_observations("wid_hweal_dist", batch_size=2,
                                            start_period=2023))
    assert [len(b) for b in batches] == [2, 1]
    assert {o.time.year for b in batches for o in b} == {1995, 2024}


def test_an_unknown_dataset_is_refused():
    source = WidSource(_client({}, {}))
    with pytest.raises(KeyError, match="not a WID dataset"):
        source.fetch_metadata("nama_10_gdp")


def test_wid_has_no_catalogue():
    assert not WidSource(_client({}, {})).fetch_catalogue_updates()
