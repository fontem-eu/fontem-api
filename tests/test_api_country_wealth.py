"""Tests for /countries/wealth and /countries/{code}/wealth.

The store is faked by rows that the fake filters exactly as the SQL does
(dataset, geo, first year, a set of values per dimension), so a read that
asks for the wrong slice comes back empty here too instead of being
answered whatever it asked.
"""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

from datetime import date

import pytest

from src.api.routers import country_wealth as w
from tests.dishka_fixtures import cleanup_dishka, make_test_client


def _wid(geo, year, series, group, value):
    return {"dataset": w.WID_DIST, "geo": geo, "time": date(year, 1, 1),
            "dimensions": {"series": series, "percentile": group, "pop": "j", "age": "992"},
            "value": value}


def _macro(geo, year, series, value):
    return {"dataset": w.WID_MACRO, "geo": geo, "time": date(year, 1, 1),
            "dimensions": {"series": series, "percentile": "p0p100", "pop": "i",
                           "age": "999"},
            "value": value}


#: The power of ten the ECB states for each unit (EUR_R_NH is in thousands).
_MULT = {"EUR_R_NH": "3", "EUR": "6"}


def _ecb(geo, day, key, value):
    """``key`` is ACCOUNT_ENTRY.INSTR_ASSET.DWA_GRP.UNIT_MEASURE."""
    entry, instr, grp, unit = key.split(".")
    return {"dataset": w.ECB_DWA, "geo": geo, "time": day,
            "dimensions": {"ref_sector": "S14", "account_entry": entry, "sto": "LE",
                           "instr_asset": instr, "dwa_grp": grp, "unit_measure": unit,
                           "valuation": "S", "transformation": "N",
                           "unit_mult": _MULT.get(unit, "0")},
            "value": value}


Q4, Q1 = date(2025, 10, 1), date(2026, 1, 1)

# France 2024, as WID publishes it (the base year is 2025, euro rate 1).
FRANCE = [
    _wid("FR", 2024, "shweal", "p0p100", 1.0),
    _wid("FR", 2024, "ahweal", "p0p100", 276775.2),
    _wid("FR", 2024, "shweal", "p0p50", 0.0484),
    _wid("FR", 2024, "ahweal", "p0p50", 26775.3),
    _wid("FR", 2024, "thweal", "p0p50", -842.3),
    _wid("FR", 2024, "shweal", "p90p100", 0.5988),
    _wid("FR", 2024, "thweal", "p90p100", 557433.7),
    _wid("FR", 2024, "shweal", "p99p100", 0.2768),
    _wid("FR", 2024, "ahweal", "p99p100", 7661066.1),
    _wid("FR", 2024, "thweal", "p99p100", 2253056.5),
    _wid("FR", 2024, "shweal", "p99.999p100", 0.0558),
    _wid("FR", 2024, "thweal", "p99.999p100", 798715008.0),
    _wid("FR", 1913, "shweal", "p99p100", 0.55),
    _wid("FR", 1913, "shweal", "p90p100", 0.85),
    # A group the profile does not show: never in the answer.
    _wid("FR", 2024, "shweal", "p50p51", 0.004),
    _macro("FR", 2024, "npopul", 52_956_956),
    _macro("FR", 2024, "inyixx", 0.988),
    _macro("FR", 2025, "inyixx", 1.0),
    _macro("FR", 2024, "xlceux", 1.0),
    _macro("FR", 2025, "xlceux", 1.0),
    _ecb("FR", Q4, "_Z.NWA.T10.PT", 54.1),
    _ecb("FR", Q1, "_Z.NWA.T10.PT", 54.64),
    _ecb("FR", Q1, "_Z.NWA.T5.PT", 40.84),
    _ecb("FR", Q1, "_Z.NWA.B50.PT", 4.96),
    _ecb("FR", Q1, "_Z.NWA._Z.GI", 70.97),
    _ecb("FR", Q1, "N.NWA._Z.EUR_MD", 174423.68),
    _ecb("FR", Q1, "N.NWA.D10.EUR_R_NH", 2394.44),
    _ecb("FR", Q1, "A.NUN.D10.EUR_R_NH", 1098.47),
    _ecb("FR", Q1, "A.F51M.D10.EUR_R_NH", 375.11),
    _ecb("FR", Q1, "L.F4B.D10.EUR_R_NH", -100.65),
    # Total assets: a sum of the parts, never one of them.
    _ecb("FR", Q1, "A.F_NNA.D10.EUR_R_NH", 2526.12),
    _ecb("FR", Q1, "A.NUN.B50.EUR_R_NH", 46.23),
    # The previous quarter's balance sheet is history, not the composition.
    _ecb("FR", Q4, "A.NUN.B50.EUR_R_NH", 45.0),
]

# Poland: zloty at 2025 prices, 4.6919 to the euro that year. The ECB does
# not cover it.
POLAND = [
    _wid("PL", 2024, "shweal", "p99p100", 0.2992),
    _wid("PL", 2024, "ahweal", "p99p100", 12_749_000.0),
    _wid("PL", 2024, "thweal", "p99p100", 3_761_100.0),
    _wid("PL", 2024, "ahweal", "p0p100", 426_120.0),
    _macro("PL", 2024, "npopul", 30_831_100),
    _macro("PL", 2025, "inyixx", 1.0),
    _macro("PL", 2024, "xlceux", 4.3087),
    _macro("PL", 2025, "xlceux", 4.6919),
]

GREECE = [_wid("EL", 2024, "shweal", "p99p100", 0.2427),
          _ecb("EL", Q1, "_Z.NWA.T10.PT", 51.0)]


class _Store:
    """``fetch_points`` over fixed rows, filtering as the SQL does."""

    configured = True

    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def fetch_points(self, dataset, *, dims, geo=None, since=None):
        self.calls.append((dataset, dims, geo, since))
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
    store = _Store(FRANCE + POLAND + GREECE)
    app.state.fontem_stats_source = store
    test_client = make_test_client()
    test_client.store = store
    yield test_client
    app.state.fontem_stats_source = before
    cleanup_dishka()


# ── A member state's profile ──────────────────────────────────────

def test_a_profile_lists_the_groups_bottom_to_top_with_their_people(client):
    wid = client.get("/countries/FRA/wealth").json()["wid"]
    assert (wid["year"], wid["price_year"], wid["adults"]) == (2024, 2025, 52_956_956)
    assert wid["average_eur"] == 276775.2
    assert [g["group"] for g in wid["groups"]] == [
        "p0p50", "p90p100", "p99p100", "p99.999p100"]
    top = wid["groups"][-1]
    # 0.001% of 53 million adults is 530 people.
    assert (top["fraction"], top["adults"], top["threshold_eur"]) == (1e-05, 530, 798715008.0)
    # The poorest adult's net worth is no threshold to show.
    assert wid["groups"][0]["threshold_eur"] is None


def test_the_timeline_carries_every_year_of_the_four_groups(client):
    history = client.get("/countries/FRA/wealth").json()["wid"]["history"]
    assert history[0] == {"year": 1913, "top1": 0.55, "top10": 0.85}
    assert history[-1]["year"] == 2024
    assert history[-1]["top1"] == 0.2768
    assert "p50p51" not in str(history)


def test_local_currency_becomes_euros_at_the_base_year_rate(client):
    wid = client.get("/countries/POL/wealth").json()["wid"]
    top1 = wid["groups"][0]
    # 2025 is the year WID's prices are in: its rate, not 2024's.
    assert top1["average_eur"] == round(12_749_000 / 4.6919, 2)
    assert top1["threshold_eur"] == round(3_761_100 / 4.6919, 2)
    assert wid["average_eur"] == round(426_120 / 4.6919, 2)
    assert top1["adults"] == 308_311


def test_the_household_view_is_the_newest_quarter_in_fractions_and_euros(client):
    ecb = client.get("/countries/FRA/wealth").json()["ecb"]
    assert ecb["period"] == "2026-Q1"
    assert (ecb["top10"], ecb["top5"], ecb["bottom50"], ecb["gini"]) == (
        0.5464, 0.4084, 0.0496, 0.7097)
    assert ecb["median_eur"] == 174423.68
    assert [h["period"] for h in ecb["history"]] == ["2025-Q4", "2026-Q1"]


def test_a_groups_balance_sheet_is_in_euros_with_debts_positive(client):
    ecb = client.get("/countries/FRA/wealth").json()["ecb"]
    assert ecb["composition_period"] == "2026-Q1"
    by = {g["group"]: g for g in ecb["composition"]}
    assert list(by) == ["B50", "D10"]
    assert by["D10"]["net_eur"] == 2_394_440.0
    assert by["D10"]["assets_eur"] == {"housing": 1_098_470.0, "unlisted_equity": 375_110.0}
    assert by["D10"]["liabilities_eur"] == {"mortgages": 100_650.0}
    assert by["B50"]["assets_eur"] == {"housing": 46_230.0}


def test_a_member_the_ecb_does_not_cover_has_no_household_view(client):
    body = client.get("/countries/POL/wealth").json()
    assert body["ecb"] is None
    assert body["wid"] is not None


def test_greece_is_gr_outside_and_el_in_the_store(client):
    body = client.get("/countries/grc/wealth").json()
    assert (body["code"], body["iso2"]) == ("GRC", "GR")
    assert body["wid"]["groups"][0]["share"] == 0.2427
    assert body["ecb"]["top10"] == 0.51


@pytest.mark.parametrize("code", ["RUS", "GBR", "XX", "QQQ"])
def test_only_member_states_have_a_profile(client, code):
    assert client.get(f"/countries/{code}/wealth").status_code == 404
    assert client.store.calls == []


def test_a_member_with_nothing_loaded_is_not_found(client):
    assert client.get("/countries/DEU/wealth").status_code == 404


def test_every_answer_names_its_sources_and_units(client):
    sources = client.get("/countries/FRA/wealth").json()["sources"]
    assert {s["name"] for s in sources} == {
        "WID.world", "ECB statistics (distributional wealth accounts)"}
    assert all(s["unit"] for s in sources)


# ── The comparison ────────────────────────────────────────────────

def test_wealth_is_not_taken_for_a_country_code(client):
    body = client.get("/countries/wealth").json()
    assert "countries" in body


def test_the_comparison_has_each_members_newest_figures(client):
    rows = {c["code"]: c for c in client.get("/countries/wealth").json()["countries"]}
    assert list(rows) == ["GRC", "FRA", "POL"]
    assert rows["FRA"]["wid"] == {"year": 2024, "bottom50": 0.0484, "top10": 0.5988,
                                  "top1": 0.2768, "average_eur": 276775.2}
    assert rows["FRA"]["ecb"]["period"] == "2026-Q1"
    assert rows["FRA"]["ecb"]["top10"] == 0.5464
    assert rows["POL"]["ecb"] is None
    assert rows["POL"]["wid"]["average_eur"] == round(426_120 / 4.6919, 2)


def test_without_a_stats_store_the_answer_says_so(client):
    client.store.configured = False
    assert client.get("/countries/FRA/wealth").status_code == 503
    assert client.get("/countries/wealth").status_code == 503


# ── Pieces ────────────────────────────────────────────────────────

@pytest.mark.parametrize("group,fraction", [
    ("p0p50", 0.5), ("p90p100", 0.1), ("p99.9p100", 0.001), ("p99.999p100", 0.00001)])
def test_group_fraction(group, fraction):
    assert w.group_fraction(group) == fraction


def test_group_fraction_rejects_anything_else():
    with pytest.raises(ValueError):
        w.group_fraction("top1")


@pytest.mark.parametrize("day,label", [
    (date(2026, 1, 1), "2026-Q1"), (date(2026, 4, 1), "2026-Q2"),
    (date(2025, 10, 1), "2025-Q4")])
def test_quarter(day, label):
    assert w.quarter(day) == label


def test_without_a_price_index_the_newest_rate_is_used():
    macro = [_macro("SE", 2024, "xlceux", 11.43), _macro("SE", 2025, "xlceux", 11.14)]
    assert w.euro_rate(macro) == (2025, 11.14)
    assert w.euro_rate([]) == (None, 1.0)


def test_both_routes_are_agent_tools(client):
    paths = client.get("/openapi.json").json()["paths"]
    names = {paths[p]["get"]["x-agent-tool"]["name"]
             for p in ("/countries/wealth", "/countries/{code}/wealth")}
    assert names == {"compare_wealth_concentration", "country_wealth"}


def test_the_routes_document_every_status_they_answer(client):
    paths = client.get("/openapi.json").json()["paths"]
    assert {"503"} <= set(paths["/countries/wealth"]["get"]["responses"])
    assert {"404", "503"} <= set(paths["/countries/{code}/wealth"]["get"]["responses"])
