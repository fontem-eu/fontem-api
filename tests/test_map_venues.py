"""map_venues: venues' OpenFIGI codes and Yahoo suffixes, from the services' answers.

The fakes answer the way OpenFIGI and Yahoo answered on 2026-11-23: Mota-Engil's
ISIN at XLIS is PL, at TQEX is T1; Yahoo's search for M09 returns Mota-Engil on
five German exchanges, for BYG Big Yellow in London and Bouygues on Xetra.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from unittest.mock import MagicMock

from fontem_event_schemas import validate

from src.etl import map_venues as mv

MOTA_ISIN, BIG_YELLOW_ISIN = "PTMEN0AE0005", "GB0002869419"

VENUES = {
    "XLIS": {"mic": "XLIS", "name": "EURONEXT - EURONEXT LISBON", "city": "LISBON",
             "iso2": "PT", "status": "ACTIVE"},
    "TQEX": {"mic": "TQEX", "name": "TURQUOISE EUROPE", "city": "LONDON",
             "iso2": "GB", "status": "ACTIVE"},
    "XLON": {"mic": "XLON", "name": "LONDON STOCK EXCHANGE", "acronym": "LSE",
             "city": "LONDON", "iso2": "GB", "status": "ACTIVE"},
    "XSTU": {"mic": "XSTU", "name": "BOERSE STUTTGART", "city": "STUTTGART",
             "iso2": "DE", "status": "ACTIVE"},
    "XDUS": {"mic": "XDUS", "name": "BOERSE DUESSELDORF", "city": "DUESSELDORF",
             "iso2": "DE", "status": "ACTIVE"},
    "XOLD": {"mic": "XOLD", "name": "A CLOSED VENUE", "iso2": "GB", "status": "EXPIRED",
             "codes": ["ZZ"], "suffix": "OL"},
}

FIGI = {  # (isin, mic) -> OpenFIGI codes there
    (MOTA_ISIN, "XLIS"): {"PL"}, (MOTA_ISIN, "TQEX"): {"T1"},
    (BIG_YELLOW_ISIN, "XLON"): {"LN"}, (BIG_YELLOW_ISIN, "TQEX"): {"T1"},
    (MOTA_ISIN, "XSTU"): {"GS"}, (MOTA_ISIN, "XDUS"): {"GD"},
}


def figi(payload):
    return [{"data": [{"exchCode": c} for c in sorted(FIGI.get((j["idValue"], j["micCode"]), ()))]}
            if FIGI.get((j["idValue"], j["micCode"])) else {"warning": "No identifier found."}
            for j in payload]


def _q(symbol, exchange, name, disp=""):
    return {"symbol": symbol, "exchange": exchange, "longname": name,
            "exchDisp": disp, "quoteType": "EQUITY"}


YAHOO = {
    "EGL": [_q("EGLN.L", "LSE", "iShares Physical Gold ETC"),
            _q("EGL.LS", "LIS", "Mota-Engil, SGPS, S.A.", "Lisbon Stock Exchange")],
    "M09": [_q("M09.F", "FRA", "Mota-Engil, SGPS, S.A.", "Frankfurt"),
            _q("M09.DU", "DUS", "Mota-Engil", "Dusseldorf Stock Exchange"),
            _q("M09.SG", "STU", "Mota-Engil", "Stuttgart")],
    "BYG": [_q("BYG.L", "LSE", "Big Yellow Group Plc", "London"),
            _q("BYG.DE", "GER", "Bouygues SA", "XETRA")],
}


def search(query):
    return YAHOO.get(query, [])


def _samples():
    return mv.sample_listings([
        {"ticker": MOTA_ISIN, "mic": "XLIS", "isin": MOTA_ISIN, "name": "MOTA-ENGIL SGPS S.A."},
        {"ticker": MOTA_ISIN, "mic": "XSTU", "isin": MOTA_ISIN, "name": "MOTA-ENGIL SGPS S.A."},
        {"ticker": MOTA_ISIN, "mic": "XDUS", "isin": MOTA_ISIN, "name": "MOTA-ENGIL SGPS S.A."},
        {"ticker": "EGL", "exchange": "PL", "isin": MOTA_ISIN, "name": "MOTA-ENGIL SGPS S.A."},
        {"ticker": "M09", "exchange": "GS", "isin": MOTA_ISIN, "name": "MOTA-ENGIL SGPS S.A."},
        {"ticker": "M09", "exchange": "GD", "isin": MOTA_ISIN, "name": "MOTA-ENGIL SGPS S.A."},
        {"ticker": "BYG", "exchange": "LN", "isin": BIG_YELLOW_ISIN,
         "name": "BIG YELLOW GROUP PLC"},
        {"ticker": "EGLU", "exchange": "T1", "isin": MOTA_ISIN, "name": "MOTA-ENGIL SGPS S.A."},
    ])


def _mapped():
    return {m["mic"]: m for m in mv.map_venues(VENUES, _samples(), figi, search,
                                               today="2026-11-23")}


def test_a_mics_own_isins_tell_its_openfigi_code():
    assert _mapped()["XLIS"]["openfigi_codes"] == ["PL"]


def test_a_code_on_no_known_mic_is_found_among_its_countrys_venues():
    """LN and T1 come only from OpenFIGI-sourced listings (no MIC); asked
    about Big Yellow's GB ISIN at every GB venue, OpenFIGI places them."""
    mapped = _mapped()
    assert mapped["XLON"]["openfigi_codes"] == ["LN"]
    assert mapped["TQEX"]["openfigi_codes"] == ["T1"]


def test_yahoo_gives_the_venue_its_suffix_when_the_company_is_the_same():
    mapped = _mapped()
    assert (mapped["XLIS"]["yahoo_exchange"], mapped["XLIS"]["yahoo_suffix"]) == ("LIS", "LS")
    assert mapped["XLON"]["yahoo_suffix"] == "L"   # not Bouygues' BYG.DE


def test_one_share_on_every_german_exchange_is_told_apart_by_the_venue_name():
    mapped = _mapped()
    assert (mapped["XSTU"]["yahoo_exchange"], mapped["XSTU"]["yahoo_suffix"]) == ("STU", "SG")
    assert (mapped["XDUS"]["yahoo_exchange"], mapped["XDUS"]["yahoo_suffix"]) == ("DUS", "DU")


def test_a_venue_yahoo_does_not_answer_for_has_no_suffix():
    tqex = _mapped()["TQEX"]
    assert tqex["yahoo_exchange"] is None and tqex["yahoo_suffix"] is None


def test_a_venue_mapped_before_and_unanswered_now_is_cleared():
    old = _mapped()["XOLD"]
    assert old["openfigi_codes"] == [] and old["yahoo_suffix"] is None


def test_every_mapping_is_a_valid_event():
    for m in _mapped().values():
        validate("MapVenueCodes", 1, m)


def test_an_ambiguous_venue_gets_no_answer():
    votes = mv.YahooVotes()
    votes.answered["XFOO"] = 2
    votes.pairs["XFOO"].update({("AAA", "A"): 2, ("BBB", "B"): 2})
    assert mv.suffix_of("XFOO", votes, {"name": "SOMEWHERE ELSE"}) is None


def test_yahoo_ticker_and_symbol_spelling():
    assert mv.yahoo_ticker("BRK/B") == "BRK-B"
    assert mv.yahoo_ticker("BP/") == "BP"
    assert mv.split_symbol("EGL.LS") == ("EGL", "LS")
    assert mv.split_symbol("BRK-B") == ("BRK-B", "")


def test_same_company_compares_first_words():
    assert mv.same_company("MOTA-ENGIL SGPS S.A.", "Mota-Engil, SGPS, S.A.")
    assert mv.same_company("THE COCA-COLA COMPANY", "Coca-Cola Company (The)")
    assert not mv.same_company("BIG YELLOW GROUP PLC", "Bouygues SA")


def test_emit_sends_one_mapping_per_venue():
    log, batch = MagicMock(), MagicMock()
    log.batch.return_value.__enter__ = MagicMock(return_value=batch)
    log.batch.return_value.__exit__ = MagicMock(return_value=False)
    mappings = list(_mapped().values())
    assert mv.emit(log, mappings) == len(mappings)
    assert {c.args[0] for c in batch.upsert.call_args_list} == {"MapVenueCodes"}
    assert batch.upsert.call_args_list[0].kwargs["domain"] == "venue"
