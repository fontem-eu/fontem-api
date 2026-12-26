"""Tests for /countries: a country's profile and its goods trade."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,protected-access,redefined-outer-name

import threading

import pytest

from src.api.routers import countries as c
from tests.dishka_fixtures import _FakeNeo4jClient, cleanup_dishka, make_test_client

LATEST = "2026-08"
COUNTRIES = {
    "DEU": {"code": "DEU", "label": "Germany", "description": "EU member state",
            "nuts": {"code": "DE", "label": "Deutschland"}},
    "RUS": {"code": "RUS", "label": "Russian Federation (Russia)", "description": None,
            "nuts": None},
    "HUN": {"code": "HUN", "label": "Hungary", "description": "EU member state",
            "nuts": {"code": "HU", "label": "Magyarország"}},
    # Reports in the data until 2020, so a REPORTED_BY edge exists.
    "GBR": {"code": "GBR", "label": "United Kingdom", "description": None,
            "nuts": None},
}


def _months(first, rest=0.0):
    return [first] + [rest] * 11


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def single(self):
        return self._rows[0] if self._rows else None

    def data(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _Session:
    """Answers the router's queries from fixed rows, keyed on what the query
    is for — and records them, so a test can see which index was named."""

    def __init__(self, grouped=None, prev=None, years=None, series=None):
        self.grouped, self.prev = grouped or [], prev or []
        self.years, self.series = years or [], series or []
        self.queries: list[tuple[str, dict]] = []

    def run(self, query, **params):
        self.queries.append((query, params))
        for marker, answer in (
            ("MATCH (c:Country {code: $code})", self._country),
            ("TradeWatermark", lambda _p: [{"p": LATEST}]),
            ("WHERE n.code IN $codes", self._labels),
            ("AS months ORDER BY v DESC",
             lambda p: self.prev if p.get("year") == 2024 else self.grouped),
            ("f.flow AS fl", lambda _p: self.years),
            ("AS q ORDER BY y", lambda _p: self.series),
            ("MATCH (c:Country) RETURN", self._all_countries),
        ):
            if marker in query:
                return _Result(answer(params))
        raise AssertionError(f"unexpected query: {query}")

    @staticmethod
    def _country(params):
        """Evaluates the query's `c.code IN $members AS reporter`."""
        row = COUNTRIES.get(params["code"])
        return [{**row, "reporter": row["code"] in params["members"]}] if row else []

    @staticmethod
    def _labels(params):
        names = {"NLD": "Netherlands", "CHN": "China", "HUN": "Hungary",
                 "2711": "Petroleum gas"}
        return [{"code": k, "label": names.get(k)} for k in params["codes"]]

    @staticmethod
    def _all_countries(params):
        return [{"code": row["code"], "label": row["label"],
                 "reporter": row["code"] in params["members"]}
                for row in COUNTRIES.values()]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Neo4j(_FakeNeo4jClient):
    def __init__(self, session):
        self._session = session

    def session(self):
        return self._session


@pytest.fixture(autouse=True)
def _fresh_cache():
    c._cache.clear()
    c._refreshing.clear()
    yield
    c._cache.clear()
    c._refreshing.clear()


@pytest.fixture
def api():
    def make(session):
        return make_test_client(neo4j_client=_Neo4j(session))
    yield make
    cleanup_dishka()


# ── Perspective ──────────────────────────────────────────────────────


def test_a_member_state_is_read_from_its_own_declarations():
    flt = c.TradeFilter({**COUNTRIES["DEU"], "reporter": True}, "import", year=2025,
                        counterpart="CHN", product="27")
    assert flt.match() == "MATCH (f:TradeFlow) USING INDEX f:TradeFlow(reporter, year)"
    assert flt.params == {"code": "DEU", "flow": "import", "year": 2025,
                          "counterpart": "CHN", "product": "27"}
    assert "f.partner = $counterpart" in flt.where
    assert "f.product STARTS WITH $product" in flt.where


def test_another_country_is_the_mirror_of_what_members_declared():
    """Russia's exports are what members say they imported from it."""
    flt = c.TradeFilter({**COUNTRIES["RUS"], "reporter": False}, "export", year=2025,
                        counterpart="HUN")
    assert flt.match("product") == ("MATCH (f:TradeFlow) "
                                     "USING INDEX f:TradeFlow(partner, year)")
    assert flt.params["flow"] == "import"
    assert "f.reporter = $counterpart" in flt.where
    assert flt.flow_of("import") == "export"


def test_a_mirror_counts_todays_members_only():
    """The UK's declarations until 2020 are not 'the EU' in a mirror, or
    Brexit would read as a 2021 fall in every partner's trade with it."""
    flt = c.TradeFilter({**COUNTRIES["RUS"], "reporter": False}, "export")
    assert "f.reporter IN $members" in flt.where
    assert "GBR" not in flt.params["members"]
    assert len(flt.params["members"]) == 27
    assert flt.match() == "MATCH (f:TradeTotal) USING INDEX f:TradeTotal(partner)"


def test_a_question_over_every_product_reads_the_totals():
    """A year of Germany is ~190,000 flows and ~500 totals: anything that
    does not filter or group on a product reads the totals."""
    deu = {**COUNTRIES["DEU"], "reporter": True}
    assert c.TradeFilter(deu, "import").match() == (
        "MATCH (f:TradeTotal) USING INDEX f:TradeTotal(reporter)")
    assert c.TradeFilter(deu, "import", year=2025, counterpart="RUS").match("partner") == (
        "MATCH (f:TradeTotal) USING INDEX f:TradeTotal(reporter)")
    # Rows by heading or chapter, or a product filter, need the flows.
    assert "TradeFlow(reporter, year)" in c.TradeFilter(deu, "import", year=2025).match("chapter")
    assert "TradeFlow(reporter)" in c.TradeFilter(deu, "import", product="2709").match()


def test_months_published_and_the_latest_full_year():
    assert c.months_published(2025, LATEST) == 12
    assert c.months_published(2026, LATEST) == 8
    assert c.months_published(2027, LATEST) == 0
    assert c.latest_full_year(LATEST) == 2025
    assert c.latest_full_year("2025-12") == 2025
    assert c.latest_full_year(None) is None


def test_iso2_names_countries_but_not_pseudo_partners():
    assert c.iso2("DEU") == "DE"
    assert c.iso2("XKX") == "XK"
    assert c.iso2("QS") is None


# ── Shaping ──────────────────────────────────────────────────────────


def test_a_partial_year_is_compared_with_the_same_months_before():
    rows = [{"k": "NLD", "v": 30.0, "q": 3, "months": [10.0, 20.0] + [0.0] * 10},
            {"k": "CHN", "v": 10.0, "q": 1, "months": [5.0, 5.0] + [0.0] * 10}]
    prev = {"NLD": [1.0, 2.0, 100.0] + [0.0] * 9}
    out = c.shape_rows(rows, prev, {"NLD": "Netherlands"}, months=2, limit=1)
    nld = out["rows"][0]
    assert nld["prev_value_eur"] == 3.0          # Jan+Feb, not the whole year
    assert nld["monthly_value_eur"] == [10.0, 20.0]
    assert nld["share"] == 0.75
    assert out["row_count"] == 2
    assert len(out["rows"]) == 1
    assert out["total"] == {"value_eur": 40.0, "quantity_kg": 4, "prev_value_eur": 3.0}


def test_the_timeline_stops_at_the_newest_published_month():
    rows = [{"y": 2025, "v": [1.0] * 12, "q": [1] * 12},
            {"y": 2026, "v": [2.0] * 12, "q": [2] * 12}]
    series = c.shape_series(rows, LATEST)
    assert len(series) == 20
    assert series[-1] == {"period": "2026-08", "value_eur": 2.0, "quantity_kg": 2}


# ── Routes ───────────────────────────────────────────────────────────


def test_profile_of_a_member_state(api):
    session = _Session(years=[
        {"y": 2025, "fl": "import", "v": 1361.8, "q": 9},
        {"y": 2025, "fl": "export", "v": 1500.0, "q": 7},
        {"y": 2026, "fl": "import", "v": 873.7, "q": 6},
    ])
    r = api(session).get("/countries/deu")
    assert r.status_code == 200
    d = r.json()
    assert (d["code"], d["iso2"], d["perspective"]) == ("DEU", "DE", "reporter")
    assert d["nuts"] == {"code": "DE", "label": "Deutschland"}
    assert d["latest_full_year"] == 2025
    assert d["years"][0] == {"year": 2025, "months": 12, "imports_eur": 1361.8,
                             "imports_kg": 9, "exports_eur": 1500.0, "exports_kg": 7}
    assert d["years"][1]["months"] == 8


def test_profile_of_a_mirror_country_swaps_the_flows(api):
    """Members importing from Russia are Russia's exports."""
    session = _Session(years=[{"y": 2025, "fl": "import", "v": 25.0, "q": 3}])
    d = api(session).get("/countries/RUS").json()
    assert d["perspective"] == "partner"
    assert d["years"][0]["exports_eur"] == 25.0
    assert "imports_eur" not in d["years"][0]
    assert any("TradeTotal(partner)" in q for q, _ in session.queries)


def test_the_uk_is_a_mirror_although_it_reported_until_2020(api):
    session = _Session(years=[
        {"y": 1994, "fl": "import", "v": 5.0, "q": 1},
        {"y": 1994, "fl": "export", "v": 4.0, "q": 1},
        {"y": 2025, "fl": "import", "v": 25.0, "q": 3}])
    d = api(session).get("/countries/GBR").json()
    assert d["perspective"] == "partner"
    assert [y["year"] for y in d["years"]] == [1994, 2025]
    assert all("GBR" not in p.get("members", ["GBR"])
               for q, p in session.queries if "TradeTotal" in q and "f.year AS y" in q)


def test_trade_table_defaults_to_the_latest_full_year(api):
    session = _Session(
        grouped=[{"k": "NLD", "v": 186.7, "q": 125, "months": _months(15.9, 14.2)},
                 {"k": "CHN", "v": 102.7, "q": 11, "months": _months(8.9, 8.5)}],
        prev=[{"k": "NLD", "v": 180.0, "q": 120, "months": _months(15.0, 15.0)}])
    r = api(session).get("/countries/DEU/trade", params={"flow": "import"})
    assert r.status_code == 200
    d = r.json()
    assert (d["year"], d["months"], d["by"]) == (2025, 12, "partner")
    assert [row["label"] for row in d["rows"]] == ["Netherlands", "China"]
    assert [row["iso2"] for row in d["rows"]] == ["NL", "CN"]
    assert d["rows"][0]["prev_value_eur"] == 180.0
    assert d["rows"][1]["prev_value_eur"] is None
    assert len(d["rows"][0]["monthly_value_eur"]) == 12
    # Partners over every product, this year and last: the totals.
    grouped = [q for q, _ in session.queries if "AS months" in q]
    assert len(grouped) == 2
    assert all("MATCH (f:TradeTotal)" in q for q in grouped)


def test_trade_by_product_for_a_mirror_country_labels_headings(api):
    session = _Session(grouped=[{"k": "2711", "v": 13.2, "q": 18, "months": _months(1.9)}])
    d = api(session).get("/countries/RUS/trade", params={
        "flow": "export", "year": 2025, "by": "product", "product": "27"}).json()
    assert d["perspective"] == "partner"
    assert d["rows"][0]["label"] == "Petroleum gas"
    assert "iso2" not in d["rows"][0]
    query, params = next((q, p) for q, p in session.queries if "AS months" in q)
    assert params["flow"] == "import"
    assert params["product"] == "27"
    assert "WITH f.product AS k" in query
    assert "MATCH (f:TradeFlow) USING INDEX f:TradeFlow(partner, year)" in query


def test_unknown_country_is_404_and_a_bad_product_422(api):
    client = api(_Session())
    assert client.get("/countries/ATL").status_code == 404
    assert client.get("/countries/DEU/trade",
                      params={"flow": "import", "product": "crude"}).status_code == 422
    assert client.get("/countries/12/trade", params={"flow": "import"}).status_code == 422


def test_series_runs_across_years(api):
    session = _Session(series=[{"y": 2026, "v": _months(55.8, 10.0), "q": [1] * 12}])
    d = api(session).get("/countries/HUN/trade/series", params={
        "flow": "import", "partner": "RUS", "product": "2709"}).json()
    assert d["series"][0] == {"period": "2026-01", "value_eur": 55.8, "quantity_kg": 1}
    assert len(d["series"]) == 8
    assert any("MATCH (f:TradeFlow) USING INDEX f:TradeFlow(reporter)" in q
               for q, _ in session.queries)


def test_a_member_states_whole_timeline_reads_its_totals(api):
    session = _Session(series=[{"y": 2026, "v": _months(40.0), "q": [1] * 12}])
    d = api(session).get("/countries/DEU/trade/series", params={"flow": "export"}).json()
    assert d["series"][0]["value_eur"] == 40.0
    query = next(q for q, _ in session.queries if "AS q ORDER BY y" in q)
    assert query.startswith("MATCH (f:TradeTotal) USING INDEX f:TradeTotal(reporter) ")


def test_list_marks_member_states(api):
    d = api(_Session()).get("/countries").json()
    by_code = {row["code"]: row for row in d["countries"]}
    assert by_code["DEU"]["reporter"]
    assert by_code["DEU"]["iso2"] == "DE"
    assert by_code["RUS"]["iso2"] == "RU"
    assert not by_code["RUS"]["reporter"]
    assert not by_code["GBR"]["reporter"]


def test_answers_are_cached(api):
    session = _Session(years=[{"y": 2025, "fl": "import", "v": 1.0, "q": 1}])
    client = api(session)
    client.get("/countries/DEU")
    n = len(session.queries)
    client.get("/countries/DEU")
    assert len(session.queries) == n


def _age(key, seconds):
    at, value = c._cache[key]
    c._cache[key] = (at - seconds, value)


def _drain():
    for t in threading.enumerate():
        if t.name == "countries-cache-refresh":
            t.join(5)


def test_a_stale_answer_is_served_while_one_thread_refreshes_it():
    calls = []
    def compute():
        calls.append(1)
        return len(calls)
    assert c._cached(("k",), compute) == 1
    _age(("k",), c.CACHE_TTL_SECONDS + 1)
    assert c._cached(("k",), compute) == 1      # stale, no wait
    _drain()
    assert c._cached(("k",), compute) == 2      # refreshed in the background
    assert len(calls) == 2


def test_a_failed_refresh_keeps_the_stale_answer():
    c._cached(("k",), lambda: "old")
    _age(("k",), c.CACHE_TTL_SECONDS + 1)
    def boom():
        raise RuntimeError("neo4j down")
    assert c._cached(("k",), boom) == "old"
    _drain()
    assert c._cache[("k",)][1] == "old"
    assert not c._refreshing


def test_an_answer_too_old_to_serve_is_computed_now():
    c._cached(("k",), lambda: "old")
    _age(("k",), c.CACHE_TTL_SECONDS + c.STALE_SECONDS + 1)
    assert c._cached(("k",), lambda: "new") == "new"
