"""The price universe the export writes is the one the API reads.

The export (src/etl/export_price_universe.py) writes universe_graph.json; the
API's /{gmr_id}/listings and /{gmr_id}/prices?symbol= read it through
PriceSymbols. Here both are real: the export runs against a fake graph, the
API serves the file it wrote, with price files on disk.
"""
# pylint: disable=redefined-outer-name
from __future__ import annotations

import re
from datetime import date, timedelta
from unittest.mock import MagicMock

import pytest
from fontem_event_schemas.loader import load_schema

from src.data.graph.graph_data_source import GraphDataSource
from src.data_quality.assertions.catalog import by_id
from src.data_quality.price_index import get_price_stats
from src.etl import export_price_universe as ex
from src.etl import map_venues as mv
from tests.dishka_fixtures import cleanup_dishka, make_test_client

MOTA = "9d2d9b38-844e-57dc-b350-30241dab71d0"
VENUES = [
    {"mic": "XLIS", "name": "EURONEXT - EURONEXT LISBON", "country": "PRT",
     "category": "RMKT", "level": "OPRT", "codes": ["PL"], "suffix": "LS",
     "yahoo_codes": ["PL"], "home_share": 0.857},
    {"mic": "XDUS", "name": "BOERSE DUESSELDORF", "country": "DEU", "category": "NSPD",
     "level": "OPRT", "codes": ["GD"], "suffix": "DU", "yahoo_codes": ["GD"]},
]
ENTITY = {"gmr_id": MOTA, "name": "MOTA - ENGIL, SGPS S.A.", "country": "PRT",
          "is_fund": False, "has_contracts": True,
          "listings": [{"ticker": "M09", "exchange": "GD", "mic": None, "isin": None,
                        "currency": "EUR"},
                       {"ticker": "EGL", "exchange": "PL", "mic": None, "isin": None,
                        "currency": "EUR"}]}


class _Driver:
    def __init__(self, entity=None):
        self.entity = entity or ENTITY

    def session(self):
        entity = self.entity

        class _S:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def run(self, query, **_params):
                return [dict(v) for v in VENUES] if "Venue" in query else [dict(entity)]
        return _S()


def _bars(path, close, days=5):
    rows = [date.today() - timedelta(days=d) for d in range(days, 0, -1)]
    path.write_text("Date,Open,High,Low,Close,Volume\n" + "".join(
        f"{d},{close},{close},{close},{close},100\n" for d in rows), encoding="utf-8")


@pytest.fixture()
def client(tmp_path):
    prices = tmp_path / "prices"
    (prices / "daily").mkdir(parents=True)
    ex.export_universe(_Driver(), str(prices / "universe_graph.json"))
    _bars(prices / "daily" / "EGL.LS.csv", 4.64)
    _bars(prices / "daily" / "M09.DU.csv", 4.61)
    graph = MagicMock()
    # The company lookup by gmr_id; every other graph question finds nothing.
    def run(_cypher, **params):
        result = MagicMock()
        result.single.return_value = ({"lei": None, "name": ENTITY["name"]}
                                      if params.get("gid") == MOTA else None)
        result.data.return_value = []
        return result
    graph.session.return_value.__enter__.return_value.run.side_effect = run
    esef = tmp_path / "esef"
    esef.mkdir()
    yield make_test_client(data_source=GraphDataSource(
        neo4j_client=graph, price_data_dir=str(prices), esef_data_dir=str(esef)))
    cleanup_dishka()


def test_the_api_serves_the_listings_the_export_wrote(client):
    quotes = client.get(f"/{MOTA}/listings").json()["listings"]
    assert [(q["symbol"], q["mic"], q["home"]) for q in quotes] == [
        ("EGL.LS", "XLIS", True), ("M09.DU", "XDUS", False)]
    assert (quotes[0]["last_close"], quotes[1]["last_close"]) == (4.64, 4.61)


def test_a_company_page_s_default_price_is_the_export_s_home(client):
    assert client.get(f"/{MOTA}/prices?period=1m").json()["ticker"] == "EGL.LS"
    assert client.get(f"/{MOTA}/prices?period=1m&symbol=M09.DU").json()["ticker"] == "M09.DU"


@pytest.mark.parametrize("country, at_home", [("PRT", True), ("HUN", False)])
def test_the_home_market_check_reads_the_counts_the_export_writes(tmp_path, country, at_home):
    """The export's counts become the price layer's stats, which
    pipeline.universe_home_in_own_country judges: a key renamed on either
    side would leave the ratio None, and the check passing forever."""
    ex.export_universe(_Driver({**ENTITY, "country": country}),
                       str(tmp_path / "universe_graph.json"))
    stats = get_price_stats(str(tmp_path))
    assert stats["universe_home_own_country_ratio"] == (1.0 if at_home else 0.0)
    ok, _ = by_id()["pipeline.universe_home_in_own_country"].evaluate(stats)
    assert ok is at_home


def _props(query: str) -> set[str]:
    return set(re.findall(r"\bv\.(\w+)", query))


def test_the_venue_properties_read_are_ones_the_events_write():
    """The sink sets a :Venue's properties from UpsertVenue and MapVenueCodes
    field by field; a reader asking for any other name reads nothing."""
    written = (set(load_schema("UpsertVenue")["properties"])
               | set(load_schema("MapVenueCodes")["properties"]))
    for query in (ex.FETCH_VENUES, mv._VENUES):  # pylint: disable=protected-access
        assert _props(query) - written == set(), query
