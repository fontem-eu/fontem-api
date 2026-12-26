"""Tests for /countries/{code}/events: sourced conflicts, territorial
changes and EU sanctions on a country's timeline."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,protected-access,redefined-outer-name

import pytest

from src.api.routers import countries as c
from src.api.routers import country_events as ev
from tests.dishka_fixtures import cleanup_dishka, make_test_client


def _georgia_2008(**overrides):
    """UCDP conflict 393 as the router reads it for Russia: supporting
    side B in 2008 only."""
    row = {
        "id": 393, "side_a": "Government of Georgia", "side_b": "Republic of South Ossetia",
        "location": "Georgia", "territory": "South Ossetia", "incompatibility": 1,
        "years": [1992, 2004, 2008], "intensity": [1, 1, 1], "types": [3, 3, 4],
        "starts": ["1992-06-08", "2004-08-19", "2008-08-12"],
        "start_precisions": [1, 3, 2],
        "ends": ["1992-08-14", "2004-10-12", "2008-11-09"],
        "version": "26.1", "role": "SUPPORTS_SIDE_B",
        "party": "Government of Russia (Soviet Union)", "role_years": [2008],
    }
    row.update(overrides)
    return row


def _ukraine_war(**overrides):
    row = {
        "id": 13243, "side_a": "Government of Russia (Soviet Union)",
        "side_b": "Government of Ukraine", "location": "Russia (Soviet Union), Ukraine",
        "territory": "Crimea", "incompatibility": 3,
        "years": [2022, 2023, 2024, 2025], "intensity": [2, 2, 2, 2], "types": [2, 2, 2, 2],
        "starts": ["2022-02-24"], "start_precisions": [1], "ends": [""],
        "version": "26.1", "role": "ON_SIDE_A",
        "party": "Government of Russia (Soviet Union)", "role_years": [2022, 2023, 2024, 2025],
    }
    row.update(overrides)
    return row


def test_a_supporting_government_gets_the_episode_it_joined():
    """Russia appears in Georgia's conflict only in its 2008 episode, as a
    supporter of side B; the earlier episodes are not Russia's."""
    events = ev.conflict_events([_georgia_2008()])
    assert len(events) == 1
    event = events[0]
    assert (event["date"], event["precision"], event["end_date"]) == ("2008-08-12", 2, "2008-11-09")
    assert (event["side"], event["primary"]) == ("B", False)
    assert event["years"] == [2008]
    assert event["prominent"] is False      # internationalized, minor: a list item
    assert event["url"] == "https://ucdp.uu.se/conflict/393"


def test_an_ongoing_interstate_war_is_prominent_and_open_ended():
    events = ev.conflict_events([_ukraine_war()])
    assert len(events) == 1
    event = events[0]
    assert (event["date"], event["end_date"]) == ("2022-02-24", None)
    assert event["interstate"]
    assert event["war"]
    assert event["prominent"]
    assert (event["side"], event["primary"]) == ("A", True)


def test_a_government_that_joined_later_is_dated_by_its_year():
    """North Korea supports Russia from 2024: UCDP records the year, not a
    day, so the event says 2024 and claims no precision."""
    events = ev.conflict_events([_ukraine_war(
        role="SUPPORTS_SIDE_A", party="Government of North Korea", role_years=[2024, 2025])])
    assert len(events) == 1
    event = events[0]
    assert (event["date"], event["precision"]) == ("2024", None)
    assert event["years"] == [2024, 2025]


def test_an_event_names_the_sides_of_the_years_the_country_took_part():
    """UCDP 230 (Yemen) is one episode from 2008 with a different armed
    group on side B by 2025; Yemen's event, dated 2008, names 2008's."""
    row = _ukraine_war(
        id=230, side_a="Government of Yemen (North Yemen)",
        side_b="Forces of the Presidential Leadership Council",
        years=[2008, 2025], intensity=[2, 2], types=[3, 3],
        side_a_names=["Government of Yemen (North Yemen)"] * 2,
        side_b_names=["Ansarallah", "Forces of the Presidential Leadership Council"],
        starts=["2008-07-16"], start_precisions=[1], ends=[""],
        party="Government of Yemen (North Yemen)", role_years=[2008, 2025])
    events = ev.conflict_events([row])
    assert [(e["date"], e["side_b"]) for e in events] == [("2008-07-16", "Ansarallah")]


def test_a_conflict_without_yearly_names_uses_the_newest_years():
    events = ev.conflict_events([_ukraine_war()])
    assert events[0]["side_b"] == "Government of Ukraine"


def test_a_territorial_change_names_the_other_side():
    events = ev.change_events([{"role": "LOST_BY", "t": {
        "change_id": 890, "year": 2014, "month": 3, "procedure": 1,
        "gainer": "RUS", "gainer_name": "Russia", "loser": "UKR", "loser_name": "Ukraine",
        "area_km2": 27000.0, "population": 2400000, "independence": False,
        "military_conflict": True, "version": "6"}}])
    assert len(events) == 1
    event = events[0]
    assert event["date"] == "2014-03"
    assert event["role"] == "loser"
    assert event["prominent"] is True                    # a conquest
    assert (event["other"], event["other_name"]) == ("RUS", "Russia")
    undated = ev.change_events([{"role": "GAINED_BY", "t": {
        "change_id": 1, "year": 1992, "gainer": "SVN", "version": "6"}}])
    assert undated[0]["date"] == "1992"
    assert undated[0]["other"] is None


def _act(celex, date, rtype, relation=None, **extra):
    act = {"celex": celex, "date": date, "in_force": None, "type": rtype,
           "author": extra.get("author", "CONSIL"), "title": f"act {celex}",
           "eli": extra.get("eli")}
    if relation:
        act["relation"] = relation
    return act


def _russia_regime():
    """Regime 26 cut to a few of its acts: the two basic acts, the 6th
    package (Regulation 2022/879 with Decision 2022/884), a renewal, a
    Commission implementing regulation and a corrigendum."""
    common = {"regime": 26, "title": "Restrictive measures in view of Russia's actions "
                                      "destabilising the situation in Ukraine",
              "url": "https://www.sanctionsmap.eu/#/main/details/26", "adopted_by": "EU"}
    return [
        {**common,
         "basic": _act("32014R0833", "2014-07-31", "REG",
                       eli="http://data.europa.eu/eli/reg/2014/833/oj"),
         "linked": [_act("32022R0879", "2022-06-03", "REG", "AMENDS",
                         eli="http://data.europa.eu/eli/reg/2022/879/oj"),
                    _act("32019R1163", "2019-07-05", "REG_IMPL", "AMENDS", author="FISMA"),
                    _act("32014R0833R(01)", "2014-07-31", "REG", "CORRECTS")]},
        {**common,
         "basic": _act("32014D0512", "2014-07-31", "DEC"),
         "linked": [_act("32022D0884", "2022-06-03", "DEC", "AMENDS"),
                    _act("32023D0136", "2023-01-27", "DEC", "AMENDS"),
                    _act("32023D0136", "2023-01-27", "DEC", "EXTENDS_VALIDITY_OF")]},
    ]


def test_sanctions_are_one_event_per_regime_and_day():
    events = {e["date"]: e for e in ev.sanctions_events(_russia_regime())}
    assert sorted(events) == ["2014-07-31", "2019-07-05", "2022-06-03", "2023-01-27"]
    package = events["2022-06-03"]
    assert [a["celex"] for a in package["acts"]] == ["32022D0884", "32022R0879"]
    assert package["counts"] == {"amended": 2}
    assert package["prominent"] is True
    assert package["acts"][1]["url"] == "http://data.europa.eu/eli/reg/2022/879/oj"
    assert package["regime_url"] == "https://www.sanctionsmap.eu/#/main/details/26"


def test_establishment_is_prominent_and_its_corrigendum_rides_along():
    start = {e["date"]: e for e in ev.sanctions_events(_russia_regime())}["2014-07-31"]
    assert start["counts"] == {"established": 2, "corrected": 1}
    assert start["prominent"] is True


def test_renewals_and_commission_implementing_acts_are_list_items():
    events = {e["date"]: e for e in ev.sanctions_events(_russia_regime())}
    renewal = events["2023-01-27"]
    assert renewal["counts"] == {"renewed": 1}      # amends and extends: a renewal
    assert renewal["prominent"] is False
    technical = events["2019-07-05"]
    assert technical["counts"] == {"implementing": 1}
    assert technical["prominent"] is False
    assert technical["acts"][0]["url"].endswith("uri=CELEX:32019R1163")


def test_a_decision_amendment_alone_does_not_mark_the_chart():
    """Listings under Decision 2014/145 amend the decision every few
    weeks; only a Council regulation changes the measures."""
    rows = [{"regime": 36, "title": "Ukraine territorial integrity", "url": "u",
             "adopted_by": "EU", "basic": _act("32014D0145", "2014-03-17", "DEC"),
             "linked": [_act("32022D0265", "2022-02-23", "DEC", "AMENDS")]}]
    events = {e["date"]: e for e in ev.sanctions_events(rows)}
    assert events["2022-02-23"]["counts"] == {"amended": 1}
    assert events["2022-02-23"]["prominent"] is False


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def data(self):
        return list(self._rows)


class _Session:
    def __init__(self, conflicts=(), changes=(), sanctions=()):
        self.answers = {"ArmedConflict": list(conflicts),
                        "TerritorialChange": list(changes),
                        "SanctionsRegime": list(sanctions)}
        self.codes = []

    def run(self, query, **params):
        self.codes.append(params["code"])
        label = next(k for k in self.answers if k in query)
        return _Result(self.answers[label])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Neo4j:
    def __init__(self, session):
        self._session = session

    def session(self):
        return self._session


@pytest.fixture(autouse=True)
def _fresh_cache():
    c._cache.clear()
    yield
    c._cache.clear()


@pytest.fixture
def api():
    def make(session):
        return make_test_client(neo4j_client=_Neo4j(session))
    yield make
    cleanup_dishka()


def test_the_endpoint_merges_the_three_kinds_oldest_first(api):
    session = _Session(conflicts=[_ukraine_war()], sanctions=_russia_regime())
    resp = api(session).get("/countries/rus/events")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == "RUS"
    assert set(session.codes) == {"RUS"}
    dates = [e["date"] for e in body["events"]]
    assert dates == sorted(dates)
    assert {e["kind"] for e in body["events"]} == {"armed_conflict", "sanctions"}
    assert set(body["sources"]) == {"ucdp", "eu_sanctions"}
    assert body["sources"]["ucdp"]["licence"] == "CC BY 4.0"


def test_a_country_with_no_events_has_an_empty_list(api):
    body = api(_Session()).get("/countries/ISL/events").json()
    assert body == {"code": "ISL", "events": [], "sources": {}}


def test_the_code_must_be_alpha_3(api):
    assert api(_Session()).get("/countries/R1/events").status_code == 422


def test_a_border_cession_is_listed_but_not_marked():
    """COW records Russia ceding 18 km² to China in 1996: a cession without
    fighting is a list item; one fought over, or an independence, is not."""
    def change(**t):
        return {"role": "LOST_BY", "t": {"change_id": 1, "year": 1996, "month": 4,
                                         "version": "6", **t}}
    events = ev.change_events([
        change(procedure=3, area_km2=18.0, military_conflict=False, independence=False),
        change(procedure=3, military_conflict=True, independence=False),
        change(procedure=None, military_conflict=False, independence=True)])
    assert [e["prominent"] for e in events] == [False, True, True]
