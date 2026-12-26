"""UNDP Human Development Report CSV as store observations
(src.stats_etl.undp_source).

Pinned: the HDI of every year and the newest rank, only NUTS-0 countries
kept under their store code, UNDP's aggregates and empty cells skipped, a
Latin-1 file read, the newest report's file found on the downloads page,
and the probe reading that file's Last-Modified.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from src.stats_etl.undp_source import UndpSource, newest_file, parse_csv

HEADER = "iso3,country,hdicode,region,hdi_rank_2025,hdi_2024,hdi_2025,le_2025\n"


def _rows(text):
    return [(o.geo_code, o.time.year, o.dimensions["indicator"], o.value)
            for o in parse_csv(text)]


def test_hdi_every_year_and_the_newest_rank_under_the_store_code():
    text = HEADER + ("GRC,Greece,Very High,,33,0.915,0.917,82.1\n"
                     "PRT,Portugal,Very High,,43,,0.892,82.4\n")
    assert _rows(text) == [
        ("EL", 2024, "hdi", pytest.approx(0.915)),
        ("EL", 2025, "hdi", pytest.approx(0.917)),
        ("EL", 2025, "hdi_rank", 33.0),
        ("PT", 2025, "hdi", pytest.approx(0.892)),
        ("PT", 2025, "hdi_rank", 43.0),
    ]
    first = next(parse_csv(text))
    assert first.time == datetime(2024, 1, 1, tzinfo=timezone.utc)


def test_aggregates_and_countries_outside_nuts0_are_left_out():
    text = HEADER + ("ZZK.WORLD,World,,,,0.763,0.764,73.0\n"
                     "USA,United States,Very High,,17,0.93,0.931,79.0\n"
                     "XKX,Kosovo,High,,,0.8,,\n")
    assert _rows(text) == [("XK", 2024, "hdi", pytest.approx(0.8))]


def test_a_file_without_hdi_columns_fails_loudly():
    with pytest.raises(ValueError, match="hdi_<year>"):
        list(parse_csv("iso3,country,le_2025\nPRT,Portugal,82\n"))


def test_the_newest_report_on_the_downloads_page():
    page = ('<a href="https://hdr.undp.org/sites/default/files/2025_HDR/'
            'HDR25_Composite_indices_complete_time_series.csv">2025</a>'
            '<a href="/sites/default/files/2026_HDR/'
            'HDR26_Composite_indices_complete_time_series.csv">2026</a>'
            '<a href="/sites/default/files/2026_HDR/HDR26_Statistical_Annex_HDI_Table.xlsx">x</a>')
    assert newest_file(page) == ("https://hdr.undp.org/sites/default/files/2026_HDR/"
                                 "HDR26_Composite_indices_complete_time_series.csv")
    with pytest.raises(ValueError, match="links no"):
        newest_file("<html>moved</html>")


def test_the_probe_reads_last_modified_and_the_sync_reads_a_latin1_file():
    calls = []
    csv_path = "/sites/default/files/2026_HDR/HDR26_Composite_indices_complete_time_series.csv"

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/data-center/documentation-and-downloads":
            return httpx.Response(200, text=f'<a href="{csv_path}">csv</a>')
        if request.method == "HEAD":
            return httpx.Response(200, headers={
                "last-modified": "Fri, 27 Nov 2026 13:49:52 GMT"})
        body = (HEADER + "TUR,Türkiye,Very High,ECA,49,0.861,0.864,78\n").encode("latin-1")
        return httpx.Response(200, content=body)

    src = UndpSource(http=httpx.Client(transport=httpx.MockTransport(handler)))
    meta = src.fetch_metadata("undp_hdi")
    assert meta.upstream_modified == datetime(2026, 11, 27, 13, 49, 52, tzinfo=timezone.utc)
    assert meta.dim_labels["indicator"]["hdi_rank"].startswith("Rank")
    (batch,) = list(src.iter_observations("undp_hdi"))
    assert [(o.geo_code, o.dimensions["indicator"]) for o in batch] == [
        ("TR", "hdi"), ("TR", "hdi"), ("TR", "hdi_rank")]
    assert ("HEAD", csv_path) in calls
    assert ("GET", csv_path) in calls
