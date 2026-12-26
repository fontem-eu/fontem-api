"""Tests for the graph → Yahoo price-universe exporter.

Venues are the graph's :Venue nodes as load_venues and map_venues leave
them: MIC, country, market category, OpenFIGI codes, Yahoo suffix.
"""
import json
from collections import Counter

import pytest

from src.etl import export_price_universe as ex

VENUES = [
    {"mic": "XLIS", "name": "EURONEXT - EURONEXT LISBON", "country": "PRT",
     "category": "RMKT", "level": "OPRT", "codes": ["PL"], "suffix": "LS",
     "yahoo_codes": ["PL"]},
    {"mic": "XLON", "name": "LONDON STOCK EXCHANGE", "country": "GBR",
     "category": "RMKT", "level": "OPRT", "codes": ["LN"], "suffix": "L",
     "yahoo_codes": ["LN"]},
    {"mic": "XSTU", "name": "BOERSE STUTTGART", "country": "DEU",
     "category": "RMKT", "level": "OPRT", "codes": ["GS"], "suffix": "SG",
     "yahoo_codes": ["GS"]},
    {"mic": "XNYS", "name": "NEW YORK STOCK EXCHANGE, INC.", "country": "USA",
     "category": "RMKT", "level": "OPRT", "codes": ["UN"], "suffix": "",
     "yahoo_codes": ["UN"]},
    {"mic": "TQEX", "name": "TURQUOISE EUROPE", "country": "GBR",
     "category": "MLTF", "level": "OPRT", "codes": ["T1"], "suffix": None},
]


def _entity(gmr_id, country, *listings, contracts=False, fund=False, name=None):
    return {"gmr_id": gmr_id, "name": name or gmr_id, "country": country,
            "is_fund": fund, "has_contracts": contracts,
            "listings": [dict({"mic": None, "exchange": None, "isin": None,
                               "currency": None}, **li) for li in listings]}


def _driver(rows, venues=None):
    """A fake driver: the venue query gets venues, the entity query rows."""
    venues = VENUES if venues is None else venues

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def run(self, query, **_params):
            return [dict(v) for v in venues] if "Venue" in query else [dict(r) for r in rows]

    class _D:
        def session(self):
            return _Session()

        def close(self):
            pass
    return _D()


MOTA = _entity("g-mota", "PRT",
               {"ticker": "M09", "exchange": "GS", "currency": "EUR"},
               {"ticker": "EGL", "exchange": "PL", "currency": "EUR"},
               {"ticker": "EGLU", "exchange": "T1"},
               {"ticker": "PTMEN0AE0005", "isin": "PTMEN0AE0005", "mic": "XLIS"},
               contracts=True, name="MOTA-ENGIL SGPS S.A.")


def _export(tmp_path, *rows, venues=None):
    path = tmp_path / "universe_graph.json"
    summary = ex.export_universe(_driver(list(rows), venues), str(path))
    return json.loads(path.read_text()), summary


def test_the_home_listing_is_the_primary_symbol(tmp_path):
    """Mota-Engil is listed in Stuttgart before Lisbon; Lisbon is home."""
    data, _ = _export(tmp_path, MOTA)
    assert data["g-mota"]["ticker"] == "EGL.LS"


def test_every_quoted_listing_is_kept_with_its_venue(tmp_path):
    data, _ = _export(tmp_path, MOTA)
    listings = {li["symbol"]: li for li in data["g-mota"]["listings"]}
    assert set(listings) == {"EGL.LS", "M09.SG"}   # Turquoise unquoted, ISIN no symbol
    assert listings["EGL.LS"] == {
        "symbol": "EGL.LS", "mic": "XLIS", "venue": "EURONEXT - EURONEXT LISBON",
        "country": "PRT", "currency": "EUR", "regulated": True, "home": True}
    assert listings["M09.SG"]["home"] is False


def test_abroad_only_the_venue_most_companies_call_home_wins(tmp_path):
    """An Irish company listed in New York and Stuttgart: neither is home;
    New York is home to more of the graph's companies."""
    irish = _entity("g-ie", "IRL", {"ticker": "MDT", "exchange": "GS"},
                    {"ticker": "MDT", "exchange": "UN"})
    us = [_entity(f"g-us{i}", "USA", {"ticker": f"U{i}", "exchange": "UN"}) for i in range(3)]
    de = _entity("g-de", "DEU", {"ticker": "D1", "exchange": "GS"})
    data, _ = _export(tmp_path, irish, de, *us)
    assert data["g-ie"]["ticker"] == "MDT"


def test_us_share_classes_take_yahoos_dash(tmp_path):
    data, _ = _export(tmp_path, _entity("g-brk", "USA", {"ticker": "BRK/B", "exchange": "UN"}))
    assert data["g-brk"]["ticker"] == "BRK-B"


def test_contract_winners_come_first_and_a_symbol_goes_to_one_entity(tmp_path):
    late = _entity("g-a", "GBR", {"ticker": "AAA", "exchange": "LN"})
    dup = _entity("g-b", "GBR", {"ticker": "AAA", "exchange": "LN"})
    data, summary = _export(tmp_path, late, dup, MOTA)
    assert list(data)[0] == "g-mota"
    assert ("g-a" in data) != ("g-b" in data)
    assert summary["symbols"] == 2


def test_an_entity_with_no_quoted_listing_is_skipped_and_its_codes_counted(tmp_path):
    unquoted = _entity("g-tq", "GBR", {"ticker": "TQ", "exchange": "T1"},
                       {"ticker": "ZZ1", "exchange": "ZZ"})
    data, summary = _export(tmp_path, MOTA, unquoted)
    assert "g-tq" not in data
    assert summary["skipped_no_mappable_venue"] == 1
    assert summary["unmapped_venues"] == {"T1": 2, "ZZ": 1}
    counts = json.loads((tmp_path / "universe_graph.stats.json").read_text())
    assert counts["entities"] == 2
    assert counts["symbols"] == 1
    assert counts["listings"] == 2


def test_a_code_on_venues_with_different_suffixes_names_none():
    venues = ex.VenueIndex([
        {"mic": "AAAA", "codes": ["XX"], "suffix": "A", "level": "OPRT"},
        {"mic": "BBBB", "codes": ["XX"], "suffix": "B", "level": "OPRT"}])
    assert venues.venue_of({"exchange": "XX"}) is None


def test_no_mapped_venue_keeps_the_previous_universe(tmp_path):
    path = tmp_path / "universe_graph.json"
    path.write_text('{"g": {"ticker": "OLD"}}')
    driver, out = _driver([MOTA], venues=[]), str(path)
    with pytest.raises(RuntimeError):
        ex.export_universe(driver, out)
    assert json.loads(path.read_text()) == {"g": {"ticker": "OLD"}}


def test_a_universe_that_would_halve_is_not_written(tmp_path):
    path = tmp_path / "universe_graph.json"
    previous = {f"g{i}": {"ticker": f"T{i}"} for i in range(2000)}
    path.write_text(json.dumps(previous))
    driver, out = _driver([MOTA]), str(path)
    with pytest.raises(RuntimeError):
        ex.export_universe(driver, out)
    assert len(json.loads(path.read_text())) == 2000


def test_the_output_is_fetcher_compatible(tmp_path):
    """The fetcher reads {key: {"ticker": ...}} and the listings' symbols."""
    data, _ = _export(tmp_path, MOTA)
    for entry in data.values():
        assert entry["ticker"]
        assert all(li["symbol"] for li in entry["listings"])


def test_a_run_records_its_outcome_for_the_run_log(tmp_path, monkeypatch):
    monkeypatch.setattr(ex.GraphDatabase, "driver", lambda uri, auth: _driver([MOTA]))
    monkeypatch.setattr(ex, "LAST_SUMMARY", None)
    ex.main(["--output", str(tmp_path / "universe_graph.json")])
    assert ex.LAST_SUMMARY == (
        "1 listed entities -> 1 symbols (2 listings), 0 skipped (no venue Yahoo quotes)")


def test_home_weights_count_listings_in_their_own_country():
    venues = ex.VenueIndex(VENUES)
    weights = ex.home_weights([MOTA], venues)
    assert weights == Counter({"XLIS": 2})   # EGL on PL, and the ISIN line on XLIS


def test_at_home_the_venue_its_country_s_companies_call_home_wins(tmp_path):
    """Siemens quotes in Berlin and on Xetra; '.BE' sorts first, but Xetra
    is where German shares are at home on Yahoo."""
    venues = [
        {"mic": "XBER", "name": "BOERSE BERLIN", "country": "DEU", "category": "NSPD",
         "level": "OPRT", "codes": ["GB"], "suffix": "BE", "home_share": 0.0,
         "yahoo_codes": ["GB"]},
        {"mic": "XETR", "name": "XETRA", "country": "DEU", "category": "NSPD",
         "level": "OPRT", "codes": ["GY"], "suffix": "DE", "home_share": 0.9,
         "yahoo_codes": ["GY"]},
    ]
    siemens = _entity("g-sie", "DEU", {"ticker": "SIE", "exchange": "GB"},
                      {"ticker": "SIE", "exchange": "GY"})
    data, _ = _export(tmp_path, siemens, venues=venues)
    assert data["g-sie"]["ticker"] == "SIE.DE"


def test_a_trading_platform_listing_gets_no_symbol(tmp_path):
    """OpenFIGI's tickers on trading platforms ('APLEUSD') are not Yahoo's."""
    venues = VENUES + [{"mic": "BMTF", "name": "BLOOMBERG MTF", "country": "GBR",
                        "category": "MLTF", "level": "OPRT", "codes": ["B3"], "suffix": "L",
                        "yahoo_codes": ["B3"]}]
    entity = _entity("g-x", "GBR", {"ticker": "BYG", "exchange": "LN"},
                     {"ticker": "BYGUSD", "exchange": "B3"})
    data, _ = _export(tmp_path, entity, venues=venues)
    assert [li["symbol"] for li in data["g-x"]["listings"]] == ["BYG.L"]



def test_a_code_yahoo_does_not_quote_gets_no_symbol(tmp_path):
    """OpenFIGI's currency lines share London with LN; SHELUSD is not a Yahoo
    ticker, and it must not become Shell's home."""
    venues = [{"mic": "XLON", "name": "LONDON STOCK EXCHANGE", "country": "GBR",
               "category": "RMKT", "level": "OPRT", "codes": ["E1", "LN"], "suffix": "L",
               "yahoo_codes": ["LN"]}]
    shell = _entity("g-shel", "GBR", {"ticker": "19618CAD", "exchange": "E1"},
                    {"ticker": "SHEL", "exchange": "LN"})
    data, _ = _export(tmp_path, shell, venues=venues)
    assert data["g-shel"]["ticker"] == "SHEL.L"
    assert [li["symbol"] for li in data["g-shel"]["listings"]] == ["SHEL.L"]


def test_a_code_on_several_venues_with_one_suffix_prices_without_a_venue(tmp_path):
    """The SEC list's composite US code sits on every US venue, all bare."""
    venues = [
        {"mic": "XNYS", "name": "NYSE", "country": "USA", "category": "NSPD",
         "level": "OPRT", "codes": ["UN", "US"], "suffix": "", "yahoo_codes": ["UN", "US"]},
        {"mic": "XNGS", "name": "NASDAQ GS", "country": "USA", "category": "RMKT",
         "level": "SGMT", "codes": ["UW", "US"], "suffix": "", "yahoo_codes": ["UW", "US"]},
        {"mic": "XLIS", "name": "LISBON", "country": "PRT", "category": "RMKT",
         "level": "OPRT", "codes": ["US"], "suffix": None},
    ]
    hpq = _entity("g-hpq", "USA", {"ticker": "HPQ", "exchange": "US"})
    data, _ = _export(tmp_path, hpq, venues=venues)
    (listing,) = data["g-hpq"]["listings"]
    assert (listing["symbol"], listing["mic"], listing["country"]) == ("HPQ", None, "USA")


def test_currency_lines_are_left_out(tmp_path):
    """OpenFIGI's currency lines of Mota-Engil on London: EGLUSD beside EGL."""
    venues = VENUES + [{"mic": "XLON2", "name": "LONDON", "country": "GBR",
                        "category": "RMKT", "level": "OPRT", "codes": ["XL"],
                        "suffix": "L", "yahoo_codes": ["XL"]}]
    mota = _entity("g-mota", "PRT", {"ticker": "EGL", "exchange": "PL"},
                   {"ticker": "EGLUSD", "exchange": "XL"},
                   {"ticker": "EGL1EUR", "exchange": "XL"},
                   {"ticker": "EGL", "exchange": "XL"})
    data, _ = _export(tmp_path, mota, venues=venues)
    assert sorted(li["symbol"] for li in data["g-mota"]["listings"]) == ["EGL.L", "EGL.LS"]


def test_a_share_class_letter_is_not_a_currency():
    assert not ex.currency_line("BRKA", {"BRK", "BRKA"})
    assert ex.currency_line("EGLUSD", {"EGL", "EGLUSD"})
    assert ex.currency_line("19618CAD", {"SHEL", "19618CAD"})
    assert not ex.currency_line("ABCUSD", {"XYZ", "ABCUSD"})


def test_abroad_a_venue_less_listing_is_not_preferred(tmp_path):
    """Shell's ADR in New York beats a composite-code OTC line."""
    venues = [
        {"mic": "XNYS", "name": "NYSE", "country": "USA", "category": "NSPD",
         "level": "OPRT", "codes": ["UN", "US"], "suffix": "", "yahoo_codes": ["UN", "US"]},
        {"mic": "XNGS", "name": "NASDAQ GS", "country": "USA", "category": "RMKT",
         "level": "SGMT", "codes": ["UW", "US"], "suffix": "", "yahoo_codes": ["UW", "US"]},
    ]
    shell = _entity("g-shel", "GBR", {"ticker": "RYDAF", "exchange": "US"},
                    {"ticker": "SHEL", "exchange": "UN"})
    us = [_entity(f"g-us{i}", "USA", {"ticker": f"U{i}", "exchange": "US"}) for i in range(5)]
    data, _ = _export(tmp_path, shell, *us, venues=venues)
    assert data["g-shel"]["ticker"] == "SHEL"



def test_a_composite_code_names_no_venue_even_when_one_venue_is_unquoted(tmp_path):
    """JPMorgan's SEC listing (US) must not read as Nasdaq Global Market."""
    venues = [
        {"mic": "XNMS", "name": "NASDAQ GLOBAL MARKET", "country": "USA", "category": "RMKT",
         "level": "SGMT", "codes": ["UQ", "US"], "suffix": "", "yahoo_codes": ["UQ", "US"]},
        {"mic": "XNYS", "name": "NYSE", "country": "USA", "category": "NSPD",
         "level": "OPRT", "codes": ["UN", "US"], "suffix": None},
    ]
    jpm = _entity("g-jpm", "USA", {"ticker": "JPM", "exchange": "US"})
    data, _ = _export(tmp_path, jpm, venues=venues)
    (listing,) = data["g-jpm"]["listings"]
    assert (listing["symbol"], listing["mic"], listing["venue"]) == ("JPM", None, None)
