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
    assert tqex["yahoo_exchange"] is None
    assert tqex["yahoo_suffix"] is None


def test_a_venue_mapped_before_and_unanswered_now_is_cleared():
    old = _mapped()["XOLD"]
    assert old["openfigi_codes"] == []
    assert old["yahoo_suffix"] is None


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


# ── a venue's own companies, and one venue per Yahoo exchange ────────────────

VIENNA = {"mic": "XWBO", "operating_mic": "XWBO", "name": "WIENER BOERSE AG",
          "city": "WIEN", "iso2": "AT", "country": "AUT", "status": "ACTIVE"}


def _vienna_samples():
    return mv.sample_listings([
        {"ticker": "SAN", "exchange": "AV", "isin": "ES0113900J37",
         "name": "BANCO SANTANDER, S.A.", "country": "ESP"},
        {"ticker": "EBS", "exchange": "AV", "isin": "AT0000652011",
         "name": "Erste Group Bank AG", "country": "AUT"},
        {"ticker": "ANDR", "exchange": "AV", "isin": "AT0000730007",
         "name": "ANDRITZ AG", "country": "AUT"},
    ])


def test_a_venue_is_judged_by_its_own_country_s_companies():
    """Asked about Santander's Vienna ticker, Yahoo answers with its Madrid
    quote; Austria's own companies say Vienna is .VI."""
    vienna_figi = {("ES0113900J37", "XWBO"): {"AV"}, ("AT0000652011", "XWBO"): {"AV"},
                   ("AT0000730007", "XWBO"): {"AV"}}

    def figi_(payload):
        return [{"data": [{"exchCode": c}
                          for c in vienna_figi.get((j["idValue"], j["micCode"]), ())]}
                for j in payload]
    answers = {"SAN": [_q("SAN.MC", "MCE", "Banco Santander, S.A.", "MCE")],
               "EBS": [_q("EBS.VI", "VIE", "Erste Group Bank AG", "Vienna")],
               "ANDR": [_q("ANDR.VI", "VIE", "Andritz AG", "Vienna")]}
    mapped = mv.map_venues({"XWBO": VIENNA}, _vienna_samples(), figi_,
                           lambda q: answers.get(q, []), today="2026-11-23")
    assert (mapped[0]["yahoo_exchange"], mapped[0]["yahoo_suffix"]) == ("VIE", "VI")


def test_a_yahoo_exchange_stays_with_the_venue_it_names():
    """London's LSE quote is XLON's (acronym LSE), not Aquis' (same city)."""
    venues = {
        "XLON": {"mic": "XLON", "operating_mic": "XLON", "name": "LONDON STOCK EXCHANGE",
                 "acronym": "LSE", "city": "LONDON"},
        "AQSE": {"mic": "AQSE", "operating_mic": "AQXE", "name": "AQUIS STOCK EXCHANGE",
                 "city": "LONDON"},
    }
    votes = mv.YahooVotes()
    votes.names[("LSE", "L")] = "London"
    kept = mv.one_venue_per_exchange({"XLON": ("LSE", "L"), "AQSE": ("LSE", "L")},
                                     venues, votes)
    assert kept == {"XLON": ("LSE", "L"), "AQSE": None}


def test_segments_of_one_operator_share_its_yahoo_exchange():
    venues = {"XMIL": {"mic": "XMIL", "operating_mic": "XMIL", "name": "BORSA ITALIANA"},
              "MTAA": {"mic": "MTAA", "operating_mic": "XMIL", "name": "EURONEXT MILAN"}}
    kept = mv.one_venue_per_exchange({"XMIL": ("MIL", "MI"), "MTAA": ("MIL", "MI")},
                                     venues, mv.YahooVotes())
    assert kept == {"XMIL": ("MIL", "MI"), "MTAA": ("MIL", "MI")}


def test_a_country_s_home_venue_is_the_one_yahoo_answers_its_isins_on():
    venues = {
        "XETR": {"mic": "XETR", "operating_mic": "XETR", "name": "XETRA", "iso2": "DE",
                 "country": "DEU"},
        "XBER": {"mic": "XBER", "operating_mic": "XBER", "name": "BOERSE BERLIN", "iso2": "DE",
                 "country": "DEU"},
    }
    samples = mv.sample_listings([
        {"ticker": "SIE", "exchange": "GB", "isin": "DE0007236101", "name": "SIEMENS AG",
         "country": "DEU"},
        {"ticker": "BAS", "exchange": "GY", "isin": "DE000BASF111", "name": "BASF SE",
         "country": "DEU"},
    ])
    by_isin = {"DE0007236101": [_q("SIE.DE", "GER", "Siemens AG", "XETRA")],
               "DE000BASF111": [_q("BAS.DE", "GER", "BASF SE", "XETRA")]}
    shares = mv.home_shares(venues, {"XETR": ("GER", "DE"), "XBER": ("BER", "BE")},
                            samples, lambda q: by_isin.get(q, []))
    assert shares == {"XETR": (1.0, 2), "XBER": (0.0, 2)}


# ── by ISIN first: the company's main quote, when it is the venue's ──────────

def _one_venue(venue, rows, figi_answers, yahoo_answers):
    def figi_(payload):
        return [{"data": [{"exchCode": c}
                          for c in figi_answers.get((j["idValue"], j["micCode"]), ())]}
                for j in payload]
    return mv.map_venues({venue["mic"]: venue}, mv.sample_listings(rows), figi_,
                         lambda q: yahoo_answers.get(q, []), today="2026-11-23")[0]


def test_a_venue_is_settled_by_its_companies_main_quotes():
    """Yahoo's search for "AI" lists C3.ai; Air Liquide's ISIN answers AI.PA."""
    paris = {"mic": "XPAR", "operating_mic": "XPAR", "name": "EURONEXT - EURONEXT PARIS",
             "city": "PARIS", "iso2": "FR", "country": "FRA", "status": "ACTIVE"}
    rows = [{"ticker": "AI", "exchange": "FP", "isin": "FR0000120073",
             "name": "L'AIR LIQUIDE SOCIETE ANONYME", "country": "FRA"},
            {"ticker": "POXEL", "exchange": "FP", "isin": "FR0012432516",
             "name": "POXEL", "country": "FRA"}]
    yahoo = {"AI": [_q("AI", "NYQ", "C3.ai, Inc.", "NYSE")],
             "FR0000120073": [_q("AI.PA", "PAR", "L'Air Liquide S.A.", "Paris")],
             "FR0012432516": [_q("POXEL.PA", "PAR", "Poxel S.A.", "Paris")]}
    mapped = _one_venue(paris, rows, {("FR0000120073", "XPAR"): {"FP"}}, yahoo)
    assert (mapped["yahoo_exchange"], mapped["yahoo_suffix"]) == ("PAR", "PA")
    assert mapped["yahoo_agreeing"] == 2


def test_a_secondary_venue_ignores_the_main_quote_and_asks_by_ticker():
    """Siemens' main quote is Xetra's SIE.DE, same ticker as Duesseldorf's;
    the exchange is not Duesseldorf, so its ticker decides: SIE.DU."""
    dus = {"mic": "XDUS", "operating_mic": "XDUS", "name": "BOERSE DUESSELDORF",
           "city": "DUESSELDORF", "iso2": "DE", "country": "DEU", "status": "ACTIVE"}
    rows = [{"ticker": "SIE", "exchange": "GD", "isin": "DE0007236101",
             "name": "SIEMENS AG", "country": "DEU"}]
    yahoo = {"DE0007236101": [_q("SIE.DE", "GER", "Siemens AG", "XETRA")],
             "SIE": [_q("SIE.DE", "GER", "Siemens AG", "XETRA"),
                     _q("SIE.DU", "DUS", "Siemens AG", "Dusseldorf Stock Exchange")]}
    mapped = _one_venue(dus, rows, {("DE0007236101", "XDUS"): {"GD"}}, yahoo)
    assert (mapped["yahoo_exchange"], mapped["yahoo_suffix"]) == ("DUS", "DU")


# ── Yahoo's samples: companies' shares, every code in turn ───────────────────

def test_funds_are_not_asked_about_a_venue():
    """French mutual funds outnumber shares on Paris and Yahoo does not
    quote them under those tickers."""
    samples = mv.sample_listings([
        {"ticker": "ELAN13D", "exchange": "FP", "isin": "FR0010702902",
         "name": "R-CO CONVICTION CREDIT 12M EURO", "country": "FRA", "fund": True},
        {"ticker": "SXQPEX", "exchange": "FP", "isin": "DE000A0H08N1",
         "name": "iShares STOXX Europe 600", "country": "FRA",
         "security_type": "ETP"},
        {"ticker": "AI", "exchange": "FP", "isin": "FR0000120073",
         "name": "L'AIR LIQUIDE", "country": "FRA", "security_type": "Common Stock"},
    ])
    chosen = mv.venue_listings("XPAR", ["FP"], samples, 6, "FRA")
    assert [t for t, *_ in chosen] == ["AI"]


def test_each_of_a_venue_s_codes_is_sampled_in_turn():
    """London's currency lines (E1) do not crowd out its own LN listings."""
    rows = [{"ticker": f"X{i}EUR", "exchange": "E1", "isin": f"GB000000000{i}",
             "name": f"CO {i}", "country": "GBR"} for i in range(8)]
    rows.append({"ticker": "BYG", "exchange": "LN", "isin": "GB0002869419",
                 "name": "BIG YELLOW GROUP PLC", "country": "GBR"})
    chosen = mv.venue_listings("XLON", ["E1", "LN"], mv.sample_listings(rows), 6, "GBR")
    assert "BYG" in [t for t, *_ in chosen]



def test_a_country_s_home_is_judged_by_its_companies_shares_not_its_funds():
    """German ETFs' main quotes are not where German companies are at home."""
    venues = {
        "XETR": {"mic": "XETR", "operating_mic": "XETR", "name": "XETRA", "iso2": "DE",
                 "country": "DEU"},
        "XMUN": {"mic": "XMUN", "operating_mic": "XMUN", "name": "BOERSE MUENCHEN",
                 "iso2": "DE", "country": "DEU"},
    }
    samples = mv.sample_listings([
        {"ticker": "EXHG", "exchange": "GM", "isin": "DE000A2QP4A8", "fund": True,
         "name": "iShares STOXX Europe 600 Automobiles", "country": "DEU"},
        {"ticker": "SIE", "exchange": "GY", "isin": "DE0007236101", "name": "SIEMENS AG",
         "country": "DEU", "security_type": "Common Stock"},
    ])
    by_isin = {"DE000A2QP4A8": [_q("EXHG.MU", "MUN", "iShares", "Munich")],
               "DE0007236101": [_q("SIE.DE", "GER", "Siemens AG", "XETRA")]}
    shares = mv.home_shares(venues, {"XETR": ("GER", "DE"), "XMUN": ("MUN", "MU")},
                            samples, lambda q: by_isin.get(q, []))
    assert shares == {"XETR": (1.0, 1), "XMUN": (0.0, 1)}


def test_only_the_codes_whose_tickers_yahoo_quotes_are_the_venue_s_yahoo_codes():
    london = {"mic": "XLON", "operating_mic": "XLON", "name": "LONDON STOCK EXCHANGE",
              "acronym": "LSE", "city": "LONDON", "iso2": "GB", "country": "GBR",
              "status": "ACTIVE"}
    rows = [{"ticker": "BYGEUR", "exchange": "E1", "isin": "GB0002869419",
             "name": "BIG YELLOW GROUP PLC", "country": "GBR"},
            {"ticker": "BYG", "exchange": "LN", "isin": "GB0002869419",
             "name": "BIG YELLOW GROUP PLC", "country": "GBR"}]
    yahoo = {"GB0002869419": [_q("BYG.L", "LSE", "Big Yellow Group Plc", "London")]}
    mapped = _one_venue(london, rows, {("GB0002869419", "XLON"): {"E1", "LN"}}, yahoo)
    assert mapped["openfigi_codes"] == ["E1", "LN"]
    assert mapped["yahoo_codes"] == ["LN"]


def test_a_tied_yahoo_exchange_stays_with_the_operator_yahoo_answered_most():
    """Fukuoka's few listings are Tokyo quotes; the Japan Exchange keeps JPX."""
    # Both match Yahoo's "Tokyo" by city only: a tie on names.
    venues = {"XJPX": {"mic": "XJPX", "operating_mic": "XJPX", "name": "MAIN BOARD",
                       "city": "TOKYO"},
              "ODXE": {"mic": "ODXE", "operating_mic": "ODXE", "name": "DIGITAL BOARD",
                       "city": "TOKYO"}}
    votes = mv.YahooVotes()
    votes.names[("JPX", "T")] = "Tokyo"
    votes.by_isin["XJPX"][("JPX", "T")] = 6
    votes.pairs["ODXE"][("JPX", "T")] = 1
    kept = mv.one_venue_per_exchange({"XJPX": ("JPX", "T"), "ODXE": ("JPX", "T")},
                                     venues, votes)
    assert kept == {"XJPX": ("JPX", "T"), "ODXE": None}


TRADEGATE = {"mic": "XGAT", "operating_mic": "TGAT",
             "name": "TRADEGATE BERLIN STOCK EXCHANGE - FREIVERKEHR", "city": "BERLIN",
             "iso2": "DE", "status": "ACTIVE"}


def test_a_venue_yahoo_does_not_quote_gets_no_yahoo_exchange():
    """Yahoo has no Tradegate. Asked about a share traded there, it answers
    with the same share's Frankfurt, Dusseldorf and Stuttgart quotes, and
    "Dusseldorf Stock Exchange" named "TRADEGATE BERLIN STOCK EXCHANGE" on
    "stock exchange" alone: 705 Tradegate listings got Dusseldorf's prices."""
    codes = {**FIGI, (MOTA_ISIN, "XGAT"): {"TH"}}

    def figi_(payload):
        return [{"data": [{"exchCode": c}
                          for c in sorted(codes.get((j["idValue"], j["micCode"]), ()))]}
                for j in payload]
    samples = mv.sample_listings([
        {"ticker": MOTA_ISIN, "mic": "XDUS", "isin": MOTA_ISIN, "name": "MOTA-ENGIL SGPS S.A."},
        {"ticker": MOTA_ISIN, "mic": "XGAT", "isin": MOTA_ISIN, "name": "MOTA-ENGIL SGPS S.A."},
        {"ticker": "M09", "exchange": "GD", "isin": MOTA_ISIN, "name": "MOTA-ENGIL SGPS S.A."},
        {"ticker": "M09", "exchange": "TH", "isin": MOTA_ISIN, "name": "MOTA-ENGIL SGPS S.A."},
    ])
    venues = {"XDUS": {**VENUES["XDUS"], "operating_mic": "XDUS"}, "XGAT": TRADEGATE}
    mapped = {m["mic"]: m for m in mv.map_venues(venues, samples, figi_, search,
                                                 today="2026-11-23")}
    assert mapped["XGAT"]["openfigi_codes"] == ["TH"]
    assert mapped["XGAT"]["yahoo_suffix"] is None
    assert (mapped["XDUS"]["yahoo_exchange"], mapped["XDUS"]["yahoo_suffix"]) == ("DUS", "DU")


def test_words_every_exchange_has_name_none_of_them():
    """'Texas Stock Exchange' is not Yahoo's 'Madrid Stock Exchange CATS'."""
    texas = {"mic": "TXSE", "name": "TEXAS STOCK EXCHANGE", "city": "DALLAS"}
    madrid = {"mic": "XMAD", "name": "BOLSA DE MADRID", "city": "MADRID"}
    assert mv.name_score(("MCE", "MC"), "Madrid Stock Exchange CATS", texas) == 0
    assert mv.name_score(("MCE", "MC"), "Madrid Stock Exchange CATS", madrid) == 2


def test_yahoo_s_code_is_still_read_through_the_whole_name():
    """Yahoo calls NZX's exchange 'New Zealand'; its code NZE is spelt
    through 'NZX all markets' (the venue was mapped this way before)."""
    nzx = {"mic": "XNZE", "name": "NZX - ALL MARKETS", "city": "WELLINGTON"}
    assert mv.name_score(("NZE", "NZ"), "New Zealand", nzx) == 2
