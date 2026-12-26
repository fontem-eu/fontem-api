"""The spending page's overview: GET /spending/overview, and the graph read
behind it (GraphContractSource.get_spending_cube).

The graph is scripted (no Neo4j here). What is pinned: the window the read
is bounded to and the rules it counts by; the roll-ups to Europe, country,
sector and region; the single-bid share's sample floor; regions without a
place left out of the regional list but not of the totals; names in the
reader's language; and one read per window however many visitors ask.
The query was checked against the prod graph (2026-12-07): 305,439
contracts and 10,970 groups in 3.3 s.
"""
# pylint: disable=missing-function-docstring,protected-access,redefined-outer-name
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from src.api.routers import spending
from src.data.graph.graph_contract_source import GraphContractSource
from tests.dishka_fixtures import cleanup_dishka, make_test_client


def _cell(country, division, nuts2, contracts, value, **bids):
    return {"country": country, "division": division, "nuts2": nuts2,
            "contracts": contracts, "value_eur": value,
            "with_bids": bids.get("with_bids", 0), "single": bids.get("single", 0)}


CUBE = [
    # Portugal: construction in Lisbon, medicines with no region named.
    _cell("PRT", "45", "PT1A", 40, 4.0e8, with_bids=30, single=12),
    _cell("PRT", "33", "", 20, 1.0e8, with_bids=10, single=1),
    # Germany: construction in Berlin and extra-regio; five bid counts.
    _cell("DEU", "45", "DE30", 100, 9.0e8, with_bids=5, single=1),
    _cell("DEU", "45", "DEZZ", 5, 5.0e7),
    # France: no CPV code, a region.
    _cell("FRA", "", "FR10", 60, 6.0e8, with_bids=60, single=6),
    # A contract without a buyer country counts in Europe's totals only.
    _cell("", "33", "", 1, 1.0e6),
]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(spending, "_HELD", spending.HeldCube())
    source = MagicMock()
    source.get_spending_cube.return_value = CUBE
    test_client = make_test_client(contract_source=source)
    test_client.source = source
    yield test_client
    cleanup_dishka()


def test_europes_totals_and_every_country_by_value(client):
    r = client.get("/spending/overview")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "public, max-age=1800"
    body = r.json()
    assert body["totals"] == {"contracts": 226, "value_eur": 2.051e9,
                              "single_bidder_rate": pytest.approx(20 / 105, abs=1e-4),
                              "with_bid_count": 105, "countries": 3}
    assert [(c["code"], c["value_eur"]) for c in body["countries"]] == [
        ("DEU", 9.5e8), ("FRA", 6.0e8), ("PRT", 5.0e8)]
    by_code = {c["code"]: c for c in body["countries"]}
    # A share needs twenty contracts with a known bid count.
    assert by_code["PRT"]["single_bidder_rate"] == pytest.approx(13 / 40)
    assert by_code["DEU"]["single_bidder_rate"] is None
    assert by_code["DEU"]["with_bid_count"] == 5
    assert body["country"] is None


def test_sectors_and_regions_leave_out_what_has_neither(client):
    body = client.get("/spending/overview").json()
    assert [(s["division"], s["value_eur"]) for s in body["sectors"]] == [
        ("45", 1.35e9), ("33", 1.01e8)]
    assert body["sectors"][0]["label"] == "Construction work"
    # The extra-regio code and the empty one name no region; the value the
    # list covers says so.
    assert [(g["nuts"], g["value_eur"]) for g in body["regions"]["rows"]] == [
        ("DE30", 9.0e8), ("FR10", 6.0e8), ("PT1A", 4.0e8)]
    assert body["regions"]["known_value_eur"] == 1.9e9
    assert body["regions"]["rows"][0]["label"] == "Berlin"


def test_a_country_has_its_rank_sectors_and_regions_in_the_readers_language(client):
    body = client.get("/spending/overview?country=prt&lang=pt").json()
    pt = body["country"]
    assert (pt["code"], pt["rank"], pt["contracts"], pt["value_eur"]) == ("PRT", 3, 60, 5.0e8)
    assert [(s["division"], s["label"]) for s in pt["sectors"]] == [
        ("45", "Construção"),
        ("33", "Equipamento médico, medicamentos e produtos para cuidados pessoais")]
    assert pt["regions"] == {"known_value_eur": 4.0e8, "rows": [
        {"nuts": "PT1A", "label": "Grande Lisboa", "contracts": 40, "value_eur": 4.0e8}]}


def test_a_country_with_no_contracts_is_zero_not_missing(client):
    lu = client.get("/spending/overview?country=LUX").json()["country"]
    assert (lu["rank"], lu["contracts"], lu["value_eur"], lu["sectors"]) == (None, 0, 0.0, [])


def test_a_country_that_is_not_alpha3_is_refused(client):
    assert client.get("/spending/overview?country=P1").status_code == 422


def test_the_last_twelve_months_read_once_for_every_visitor(client):
    client.get("/spending/overview")
    client.get("/spending/overview?country=DEU&lang=de")
    assert client.source.get_spending_cube.call_count == 1
    since, until = spending.window()
    client.source.get_spending_cube.assert_called_once_with(since, until)


def test_the_window_ends_with_today_and_spans_a_year():
    assert spending.window(datetime(2026, 12, 7, 23, 0, tzinfo=timezone.utc)) == (
        "2025-12-08", "2026-12-08")


@pytest.mark.parametrize("code, region", [
    ("PT1A", "PT1A"), ("FRY1", "FRY1"), ("PTZZ", None), ("PT1", None), ("", None), (None, None)])
def test_a_region_is_a_nuts2_code_that_is_not_extra_regio(code, region):
    assert spending.region_of(code) == region


def test_the_graph_read_is_bounded_to_the_window_and_counts_the_sites_way():
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    session.run.return_value.data.return_value = CUBE
    src._neo4j.session.return_value.__enter__ = MagicMock(return_value=session)
    src._neo4j.session.return_value.__exit__ = MagicMock(return_value=False)
    assert src.get_spending_cube("2025-12-08", "2026-12-08") == CUBE
    (query,), params = session.run.call_args
    assert params == {"since": "2025-12-08", "until": "2026-12-08"}
    assert "ct.publication_date >= $since AND ct.publication_date < $until" in query
    assert "ct.is_current = true" in query
    assert "value_low_confidence" in query
    assert "ct.tenders_received = 1" in query


def _wait_for(predicate, seconds=5.0):
    """Until ``predicate()`` holds: a read behind the answer runs on its own
    thread."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


NEWER = [_cell("ESP", "45", "ES30", 10, 9.9e9)]


def test_after_expiry_the_held_groups_answer_at_once_while_newer_ones_are_read(client, monkeypatch):
    monkeypatch.setattr(spending, "_HELD", spending.HeldCube(seconds=0))
    release = threading.Event()

    def read(_since, _until):
        if client.source.get_spending_cube.call_count == 1:
            return CUBE
        release.wait(5)
        return NEWER

    client.source.get_spending_cube.side_effect = read
    assert client.get("/spending/overview").json()["totals"]["contracts"] == 226
    # Expired: the next visitor gets the held groups while a read is blocked.
    started = time.monotonic()
    assert client.get("/spending/overview").json()["totals"]["contracts"] == 226
    assert time.monotonic() - started < 2
    release.set()
    assert _wait_for(lambda: client.get("/spending/overview").json()["totals"]["contracts"] == 10)


def test_a_new_day_answers_with_the_last_window_until_its_own_is_read(client, monkeypatch):
    days = iter([("2025-12-07", "2026-12-07"), ("2025-12-08", "2026-12-08")])
    today = next(days)
    monkeypatch.setattr(spending, "window", lambda: today)
    client.source.get_spending_cube.side_effect = lambda since, until: (
        CUBE if since == "2025-12-07" else NEWER)
    assert client.get("/spending/overview").json()["window"]["since"] == "2025-12-07"
    today = next(days)
    first = client.get("/spending/overview").json()
    # The groups it answers with name the window they were read for.
    assert (first["window"]["since"], first["totals"]["contracts"]) == ("2025-12-07", 226)
    assert _wait_for(
        lambda: client.get("/spending/overview").json()["window"]["since"] == "2025-12-08")
    assert client.get("/spending/overview").json()["totals"]["contracts"] == 10


def test_a_failed_read_behind_keeps_the_held_groups_and_is_tried_again(client, monkeypatch):
    monkeypatch.setattr(spending, "_HELD", spending.HeldCube(seconds=0))
    answers = iter([CUBE, RuntimeError("neo4j unavailable"), NEWER])

    def read(_since, _until):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    client.source.get_spending_cube.side_effect = read
    assert client.get("/spending/overview").status_code == 200
    r = client.get("/spending/overview")   # starts the read that fails
    assert r.status_code == 200
    assert r.json()["totals"]["contracts"] == 226
    assert _wait_for(lambda: client.source.get_spending_cube.call_count == 2)
    assert _wait_for(lambda: client.get("/spending/overview").json()["totals"]["contracts"] == 10)
