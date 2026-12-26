"""Tests for /countries/{code}/public-finance.

The store is faked by rows filtered exactly as the SQL filters them
(dataset, geo, first year, a set of values per dimension), so a read that
asks for the wrong slice comes back empty here too. France's figures are
Eurostat's and the OECD's as published in 2026-11.
"""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

from datetime import date

import pytest

from src.api.routers import country_finance as cf
from tests.dishka_fixtures import cleanup_dishka, make_test_client


def _row(dataset, geo, year, value, **dims):
    return {"dataset": dataset, "geo": geo, "time": date(year, 1, 1),
            "dimensions": dims, "value": value}


def _main(geo, year, item, unit, value):
    return _row(cf.GOV_MAIN, geo, year, value, unit=unit, sector="S13", na_item=item)


def _exp(geo, year, cofog, unit, value):
    return _row(cf.GOV_EXP, geo, year, value, unit=unit, sector="S13", cofog99=cofog,
                na_item="TE")


def _tax(geo, year, item, unit, value):
    return _row(cf.GOV_TAX, geo, year, value, unit=unit, sector="S13_S212", na_item=item)


def _oecd(geo, year, code, unit, value):
    return _row(cf.OECD_TAX, geo, year, value, sector="S13", standard_revenue=code,
                unit_measure=unit, currency="_Z", unit_mult="0")


FRANCE = [
    _main("FR", 2025, "TE", "PC_GDP", 57.3), _main("FR", 2025, "TE", "MIO_EUR", 1714111.7),
    _main("FR", 2025, "TR", "PC_GDP", 52.2), _main("FR", 2025, "TR", "MIO_EUR", 1562519.7),
    _main("FR", 2025, "B9", "PC_GDP", -5.1), _main("FR", 2025, "B9", "MIO_EUR", -151592.0),
    _main("FR", 1995, "TE", "PC_GDP", 54.4),
    # Another sector or item: never in the answer.
    _row(cf.GOV_MAIN, "FR", 2025, 99.0, unit="PC_GDP", sector="S1311", na_item="TE"),
    _exp("FR", 2024, "TOTAL", "MIO_EUR", 1671793.8), _exp("FR", 2024, "TOTAL", "PC_GDP", 57.3),
    _exp("FR", 2024, "GF10", "MIO_EUR", 693028.8), _exp("FR", 2024, "GF10", "PC_TOT", 41.5),
    _exp("FR", 2024, "GF10", "PC_GDP", 23.7),
    _exp("FR", 2024, "GF07", "MIO_EUR", 261156.3), _exp("FR", 2024, "GF07", "PC_TOT", 15.6),
    # A COFOG group below the divisions: not one of the functions.
    _exp("FR", 2024, "GF0701", "MIO_EUR", 1.0),
    _tax("FR", 2025, "D2_D5_D91_D61_M_D995", "PC_GDP", 46.0),
    _tax("FR", 2025, "D2_D5_D91_D61_M_D995", "MIO_EUR", 1376919.0),
    _tax("FR", 2025, "D61", "PC_GDP", 16.7), _tax("FR", 2025, "D61", "MIO_EUR", 498736.0),
    _tax("FR", 2025, "D91", "PC_GDP", 0.7), _tax("FR", 2025, "D91", "MIO_EUR", 21681.0),
    _oecd("FR", 2024, "_T", "PT_B1GQ", 43.5), _oecd("FR", 2024, "_T", "PT_OTR_SECTOR", 100.0),
    _oecd("FR", 2024, "T_4200", "PT_B1GQ", 0.091587),
    _oecd("FR", 2024, "T_4210", "PT_B1GQ", 0.091587),
    _oecd("FR", 2024, "T_4210", "PT_OTR_SECTOR", 0.21),
    # In billions of national currency: UNIT_MULT 9.
    _row(cf.OECD_TAX, "FR", 2024, 2.7175, sector="S13", standard_revenue="T_4210",
         unit_measure="XDC", currency="EUR", unit_mult="9"),
    _oecd("FR", 2024, "T_4300", "PT_B1GQ", 0.66),
    _oecd("FR", 2017, "_T", "PT_B1GQ", 45.4), _oecd("FR", 2017, "T_4200", "PT_B1GQ", 0.22),
    _row(cf.OFFSHORE, "FR", 2022, 554.83, indicator="total"),
    _row(cf.OFFSHORE, "FR", 2022, 213.2, indicator="swiss"),
    _row(cf.PROFIT, "FR", 2023, 40.0, indicator="profits_shifted", counterpart="World"),
    _row(cf.PROFIT, "FR", 2023, 30.0, indicator="profits_shifted", counterpart="EU_Havens"),
    _row(cf.PROFIT, "FR", 2023, 0.21, indicator="corp_tax_lost", counterpart="World"),
    _row(cf.EFFECTIVE, "FR", 2021, 0.5, indicator="Capital_tax_rate"),
    _row(cf.EFFECTIVE, "FR", 1965, 0.3, indicator="Capital_tax_rate"),
    _row(cf.EFFECTIVE, "FR", 2021, 0.48, indicator="Labor_tax_rate"),
]

# Luxembourg: its net-wealth tax is the levy on companies (4220); Ireland
# a haven on the receiving end; Greece keyed EL; Italy only has an old
# figure, too old to rank.
OTHERS = [
    _main("LU", 2025, "TE", "PC_GDP", 44.0), _main("DE", 2025, "TE", "PC_GDP", 49.5),
    _main("EL", 2025, "TE", "PC_GDP", 47.0), _main("IT", 2019, "TE", "PC_GDP", 70.0),
    _oecd("LU", 2024, "_T", "PT_B1GQ", 38.0), _oecd("LU", 2024, "T_4200", "PT_B1GQ", 2.807),
    _oecd("LU", 2024, "T_4220", "PT_B1GQ", 2.807), _oecd("LU", 2000, "T_4210", "PT_B1GQ", 0.5),
    _oecd("DE", 2024, "T_4200", "PT_B1GQ", 0.028),
    _row(cf.PROFIT, "IE", 2023, 100.0, indicator="shifted_profits", counterpart="World"),
    _row(cf.PROFIT, "IE", 2023, 12.0, indicator="tax_won", counterpart="World"),
    # Outside the EU: never ranked against the members.
    _main("NO", 2025, "TE", "PC_GDP", 99.0),
]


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
    store = _Store(FRANCE + OTHERS)
    app.state.fontem_stats_source = store
    test_client = make_test_client()
    test_client.store = store
    yield test_client
    app.state.fontem_stats_source = before
    cleanup_dishka()


def _get(client, code="FRA"):
    resp = client.get(f"/countries/{code}/public-finance")
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_the_budget_is_the_newest_year_in_euros_and_of_gdp(client):
    budget = _get(client)["budget"]
    assert budget["year"] == 2025
    assert budget["expenditure_eur"] == 1_714_111_700_000
    assert budget["expenditure_gdp"] == 0.573
    assert budget["revenue_gdp"] == 0.522
    assert budget["balance_gdp"] == -0.051
    assert budget["balance_eur"] == -151_592_000_000
    assert budget["history"][0] == {"year": 1995, "expenditure_gdp": 0.544,
                                    "revenue_gdp": None, "balance_gdp": None}


def test_the_budget_year_has_spending_revenue_and_balance(client):
    # Denmark, 2026-11: expenditure to 2025, revenue and balance to 2023.
    client.store.rows += [
        _main("DK", 2023, "TE", "PC_GDP", 47.5), _main("DK", 2023, "TR", "PC_GDP", 51.0),
        _main("DK", 2023, "B9", "PC_GDP", 3.5), _main("DK", 2025, "TE", "PC_GDP", 47.2)]
    budget = _get(client, "DNK")["budget"]
    assert (budget["year"], budget["revenue_gdp"], budget["balance_gdp"]) == (2023, 0.51, 0.035)
    assert budget["history"][-1] == {"year": 2025, "expenditure_gdp": 0.472,
                                     "revenue_gdp": None, "balance_gdp": None}


def test_spending_lists_the_divisions_largest_first(client):
    spending = _get(client)["spending"]
    assert spending["year"] == 2024
    assert spending["total_gdp"] == 0.573
    assert [f["function"] for f in spending["functions"]] == ["GF10", "GF07"]
    assert spending["functions"][0] == {"function": "GF10", "eur": 693_028_800_000,
                                        "share": 0.415, "gdp": 0.237}


def test_revenue_has_the_total_and_its_parts(client):
    revenue = _get(client)["revenue"]
    assert (revenue["year"], revenue["total_gdp"]) == (2025, 0.46)
    assert [(p["item"], p["gdp"]) for p in revenue["parts"]] == [("D61", 0.167), ("D91", 0.007)]


def test_wealth_taxes_carry_shares_amounts_and_history(client):
    taxes = _get(client)["wealth_taxes"]
    assert taxes["year"] == 2024
    by = {c["category"]: c for c in taxes["categories"]}
    assert by["T_4210"] == {"category": "T_4210", "gdp": 0.000916, "share_of_tax": 0.0021,
                            "amount": 2_717_500_000, "currency": "EUR"}
    assert by["_T"]["currency"] is None
    assert taxes["individual_wealth_tax_last_year"] == 2024
    assert taxes["history"][0] == {"year": 2017, "property": None, "net_wealth": 0.0022,
                                   "inheritance": None}


def test_a_levy_on_companies_is_not_a_wealth_tax_on_people(client):
    taxes = _get(client, "LUX")["wealth_taxes"]
    by = {c["category"]: c["gdp"] for c in taxes["categories"]}
    assert by["T_4220"] == by["T_4200"] == 0.02807
    assert taxes["individual_wealth_tax_last_year"] == 2000


def test_tax_havens_from_the_three_files(client):
    havens = _get(client)["tax_havens"]
    assert havens["offshore"]["year"] == 2022
    assert havens["offshore"]["total_usd_bn"] == 554.83
    assert havens["offshore"]["by_location"]["swiss"] == 213.2
    shifting = havens["profit_shifting"]
    assert (shifting["year"], shifting["corp_tax_lost"]) == (2023, 0.21)
    assert shifting["eu_havens_share"] == 0.75
    rates = havens["effective_tax"]
    assert (rates["year"], rates["capital"], rates["labour"]) == (2021, 0.5, 0.48)
    assert [h["year"] for h in rates["history"]] == [1965, 2021]


def test_a_haven_shows_what_it_receives(client):
    shifting = _get(client, "IRL")["tax_havens"]["profit_shifting"]
    assert shifting["profits_received_usd_bn"] == 100.0
    assert shifting["tax_gained_usd_bn"] == 12.0
    assert shifting["profits_shifted_usd_bn"] is None


def test_headline_figures_are_ranked_among_recent_members(client):
    compare = {c["key"]: c for c in _get(client)["compare"]}
    spend = compare["expenditure_gdp"]
    # France, Germany, Greece, Luxembourg: Italy's 2019 figure is too old,
    # Norway is no member.
    assert (spend["value"], spend["rank"], spend["of"]) == (0.573, 1, 4)
    assert spend["median"] == pytest.approx((0.47 + 0.495) / 2)
    wealth = compare["net_wealth_tax_gdp"]
    assert (wealth["rank"], wealth["of"]) == (2, 3)


def test_greece_is_read_under_el(client):
    assert _get(client, "GRC")["compare"][0]["value"] == 0.47
    assert any(call[2] == ("EL",) for call in client.store.calls)


def test_spending_reads_only_recent_years(client):
    _get(client)
    (since,) = {call[3] for call in client.store.calls
                if call[0] == cf.GOV_EXP and call[2] == ("FR",)}
    assert since == date.today().year - 4


def test_not_a_member_or_no_data_is_404(client):
    assert client.get("/countries/NOR/public-finance").status_code == 404
    assert client.get("/countries/USA/public-finance").status_code == 404
    assert client.get("/countries/MLT/public-finance").status_code == 404


def test_no_store_is_503(client):
    from src.api.app import app  # pylint: disable=import-outside-toplevel
    app.state.fontem_stats_source = None
    assert client.get("/countries/FRA/public-finance").status_code == 503


def test_rank_members_breaks_ties_by_sharing_the_rank():
    points = [{"geo": g, "time": date(2025, 1, 1), "value": v, "dimensions": {}}
              for g, v in (("FR", 50.0), ("DE", 50.0), ("LU", 40.0))]
    ranks = cf.rank_members(points, cf._pct)  # pylint: disable=protected-access
    assert ranks["FR"]["rank"] == ranks["DE"]["rank"] == 1
    assert ranks["LU"]["rank"] == 3
