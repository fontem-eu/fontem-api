"""Tests for /countries/indicators.

The store is faked by rows that the fake filters exactly as the SQL does
(dataset, geo, first year, a set of values per dimension), so a read that
asks for the wrong slice comes back empty here too instead of being
answered whatever it asked. Values as the prod store holds them
(2026-12-07): Portugal's population, GDP in millions of euros, area, HDI.
"""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

from datetime import date

import pytest

from src.api.routers import country_indicators as ci
from tests.dishka_fixtures import cleanup_dishka, make_test_client


def _row(dataset, geo, year, dims, value):
    return {"dataset": dataset, "geo": geo, "time": date(year, 1, 1),
            "dimensions": dims, "value": value}


def _pop(geo, year, value):
    return _row(ci.POPULATION, geo, year, {"indic_de": "JAN"}, value)


def _gdp(geo, year, value, unit="CP_MEUR"):
    return _row(ci.GDP, geo, year, {"unit": unit, "na_item": "B1GQ"}, value)


def _area(geo, year, value, landuse="TOTAL"):
    return _row(ci.AREA, geo, year, {"unit": "KM2", "landuse": landuse}, value)


def _hdi(geo, year, indicator, value):
    return _row(ci.HDI, geo, year, {"indicator": indicator}, value)


THIS_YEAR = date.today().year

PORTUGAL = [
    _pop("PT", THIS_YEAR - 2, 11_204_347), _pop("PT", THIS_YEAR - 1, 11_387_222),
    _pop("PT", THIS_YEAR, 11_424_031),
    _gdp("PT", THIS_YEAR - 2, 291_152.8), _gdp("PT", THIS_YEAR - 1, 308_538.2),
    _gdp("PT", THIS_YEAR - 1, 330_000.0, unit="CP_MNAC"),
    _area("PT", THIS_YEAR - 1, 92_227.0), _area("PT", THIS_YEAR, 92_226.0),
    _area("PT", THIS_YEAR, 89_000.0, landuse="L0008"),
    _hdi("PT", THIS_YEAR - 2, "hdi", 0.891), _hdi("PT", THIS_YEAR - 1, "hdi", 0.892),
    _hdi("PT", THIS_YEAR - 1, "hdi_rank", 43),
]

# Greece: GDP newer than any population (no average), no HDI rank year.
GREECE = [_pop("EL", THIS_YEAR - 2, 10_400_000), _gdp("EL", THIS_YEAR - 2, 236_000.0),
          _gdp("EL", THIS_YEAR - 1, 249_725.6)]

# A NUTS-2 region and a country outside the store's NUTS-0 list.
NOISE = [_pop("PT17", THIS_YEAR, 3_000_000), _pop("UK", THIS_YEAR, 67_000_000)]


class _Store:
    """``fetch_points`` over fixed rows, filtering as the SQL does."""

    configured = True

    def __init__(self, rows):
        self.rows = rows

    def fetch_points(self, dataset, *, dims, geo=None, since=None):
        return [
            {k: r[k] for k in ("geo", "time", "dimensions", "value")}
            for r in self.rows
            if r["dataset"] == dataset
            and (not geo or r["geo"] in geo)
            and (since is None or r["time"].year >= since)
            and all(r["dimensions"].get(k) in v for k, v in dims.items())
        ]


@pytest.fixture
def client():
    from src.api.app import app  # pylint: disable=import-outside-toplevel
    before = getattr(app.state, "fontem_stats_source", None)
    app.state.fontem_stats_source = _Store(PORTUGAL + GREECE + NOISE)
    yield make_test_client()
    app.state.fontem_stats_source = before
    cleanup_dishka()


def _by_code(body):
    return {c["code"]: c for c in body["countries"]}


def test_a_country_has_its_newest_figures_each_with_its_year(client):
    r = client.get("/countries/indicators")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "public, max-age=3600"
    pt = _by_code(r.json())["PRT"]
    assert pt["iso2"] == "PT"
    assert pt["population"] == {"value": 11_424_031, "year": THIS_YEAR}
    # Millions of euros in the store, euros out; the national-currency
    # slice is not read.
    assert pt["gdp_eur"] == {"value": 308_538_200_000, "year": THIS_YEAR - 1}
    assert pt["area_km2"] == {"value": 92_226.0, "year": THIS_YEAR}
    assert pt["hdi"] == {"value": 0.892, "year": THIS_YEAR - 1, "rank": 43}


def test_gdp_per_person_divides_by_the_years_average_population(client):
    pt = _by_code(client.get("/countries/indicators").json())["PRT"]
    people = (11_387_222 + 11_424_031) / 2
    assert pt["gdp_per_person_eur"]["year"] == THIS_YEAR - 1
    assert pt["gdp_per_person_eur"]["value"] == pytest.approx(308_538.2e6 / people, abs=0.01)


def test_gdp_per_person_falls_back_to_the_newest_year_with_a_population(client):
    el = _by_code(client.get("/countries/indicators").json())["GRC"]
    # The newest GDP year has no 1 January population: the year before,
    # over its own 1 January alone (the next is not published).
    assert el["gdp_eur"]["year"] == THIS_YEAR - 1
    assert el["gdp_per_person_eur"] == {
        "value": pytest.approx(236_000e6 / 10_400_000, abs=0.01), "year": THIS_YEAR - 2}
    assert "hdi" not in el
    assert "area_km2" not in el


def test_only_the_stores_countries_are_answered(client):
    body = client.get("/countries/indicators").json()
    assert set(_by_code(body)) == {"PRT", "GRC"}
    assert {s["key"] for s in body["sources"]} == {"population", "gdp_eur", "area_km2", "hdi"}


def test_an_hdi_without_a_rank_that_year_has_none():
    out = ci.indicators(None, None, None, {2024: 0.9, 2025: 0.91}, {2024: 40})
    assert out == {"hdi": {"value": 0.91, "year": 2025, "rank": None}}


def test_without_a_store_it_is_503():
    from src.api.app import app  # pylint: disable=import-outside-toplevel
    before = getattr(app.state, "fontem_stats_source", None)
    app.state.fontem_stats_source = None
    try:
        r = make_test_client().get("/countries/indicators")
    finally:
        app.state.fontem_stats_source = before
        cleanup_dishka()
    assert r.status_code == 503
