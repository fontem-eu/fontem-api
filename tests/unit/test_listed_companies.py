"""Listed companies for the header search, answered from memory.

The search box asks "which listed companies are called this?" on every
keystroke, and the graph cannot answer that from an index: a name index
covers all 3.7M companies, the 121k listed ones are 3% of it, and nothing
on a Company says it is listed. So the old query read every listing and its
company each time — 605,081 db accesses for "Apple", 0.15 s on a warm page
cache and ~10 s on a cold one (SEARCH-04's first attempt in the promote gate,
four times in three days).

A bounded name-index lookup was measured and rejected: capped at 1,000
candidates it found nothing listed for "bank" and dropped Deutsche Telekom
and Lufthansa for "Deutsche". The directory holds the listed companies
instead and answers with the rules the query had, so what the user sees
does not change — only where the answer comes from.
"""
# pylint: disable=missing-function-docstring
from __future__ import annotations

from unittest.mock import MagicMock

from src.api.listed_companies import ListedCompanies


def _row(gmr_id, name, ticker, exchange="US", currency="USD", country="US"):
    return {"gmr_id": gmr_id, "name": name, "country": country,
            "ticker": ticker, "exchange": exchange, "currency": currency}


ROWS = [
    _row("g-aapl", "Apple Inc.", "AAPL"),
    _row("g-aple", "Apple Hospitality REIT, Inc.", "APLE"),
    _row("g-pine", "PINEAPPLE POWER CORPORATION PLC", "PINEAPPL.L", "LSE", "GBP", "GB"),
    _row("g-att", "AT&T INC.", "T-PC"),
    _row("g-att", "AT&T INC.", "TBB"),
    _row("g-att", "AT&T INC.", "T"),
    _row("g-att", "AT&T INC.", "T-PA"),
    _row("g-ba", "BOEING CO", "BA"),
    _row("g-bank", "BANKIA SA", "BANKIA.MC", "MC", "EUR", "ES"),
]


class _Graph:
    """Answers the directory's one read with whatever rows it is given."""

    def __init__(self, rows):
        self.rows = rows
        self.statements: list[str] = []

    def session(self):
        graph = self

        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def run(self, statement, **params):
                del params
                graph.statements.append(statement)
                if isinstance(graph.rows, Exception):
                    raise graph.rows
                result = MagicMock()
                result.data.return_value = graph.rows
                return result

        return _Session()


def _loaded(rows=ROWS):
    directory = ListedCompanies()
    directory.refresh(_Graph(rows))
    return directory


def _names(found):
    return [c["name"] for c in found]


# ── what the user sees ─────────────────────────────────────────
def test_apple_inc_comes_before_names_that_only_contain_apple():
    """SEARCH-04: the first card for "Apple" is AAPL."""
    found = _loaded().search("Apple", 10)
    assert _names(found) == ["Apple Inc.", "Apple Hospitality REIT, Inc.",
                             "PINEAPPLE POWER CORPORATION PLC"]
    assert found[0]["ticker"] == "AAPL"


def test_an_exact_name_beats_an_exact_ticker_beats_a_name_prefix():
    rows = [_row("g-1", "BA Holdings", "BAH"), _row("g-2", "BA", "XBA"),
            _row("g-3", "BOEING CO", "BA")]
    assert _names(_loaded(rows).search("ba", 10)) == ["BA", "BOEING CO", "BA Holdings"]


def test_a_ticker_prefix_finds_a_company_whose_name_does_not_match():
    assert _names(_loaded().search("aap", 10)) == ["Apple Inc."]


def test_matching_ignores_case():
    assert _loaded().search("APPLE INC", 10)[0]["gmr_id"] == "g-aapl"
    assert _loaded().search("bankia", 10)[0]["ticker"] == "BANKIA.MC"


def test_within_a_tier_shorter_names_come_first():
    rows = [_row("g-1", "Bank Of A Very Long Name", "B1"), _row("g-2", "Bank OZK", "OZK"),
            _row("g-3", "Bank7 Corp.", "BSVN")]
    assert _names(_loaded(rows).search("bank", 10)) == [
        "Bank OZK", "Bank7 Corp.", "Bank Of A Very Long Name"]


def test_a_company_listed_several_times_appears_once_under_its_first_listing():
    """What the query showed: it scanned listings in node order and took the
    first, so the oldest listing — usually the primary line — was the
    answer. The rows here arrive in that order, T after T-PC and TBB."""
    found = _loaded().search("AT&T", 10)
    assert [(c["gmr_id"], c["ticker"]) for c in found] == [("g-att", "T-PC")]
    rows = [_row("g-att", "AT&T INC.", "T"), _row("g-att", "AT&T INC.", "T-PC")]
    assert _loaded(rows).search("AT&T", 10)[0]["ticker"] == "T"


def test_a_ticker_match_shows_the_ticker_that_matched():
    """Searching TBB means TBB; the company's main ticker is not the answer."""
    found = _loaded().search("TBB", 10)
    assert [(c["name"], c["ticker"]) for c in found] == [("AT&T INC.", "TBB")]


def test_the_exchange_and_currency_belong_to_the_ticker_shown():
    found = _loaded().search("PINEAPPLE", 10)[0]
    assert (found["ticker"], found["exchange"], found["currency"]) == ("PINEAPPL.L", "LSE", "GBP")


def test_rows_carry_the_fields_the_search_response_is_built_from():
    found = _loaded().search("Apple Inc.", 1)[0]
    assert found == {"gmr_id": "g-aapl", "name": "Apple Inc.", "country": "US",
                     "ticker": "AAPL", "exchange": "US", "currency": "USD",
                     "is_active": True, "rank": 4}


def test_two_companies_with_one_name_keep_the_order_they_were_loaded_in():
    """Duplicates exist (two DEUTSCHE BANK AKTIENGESELLSCHAFT in the shared
    graph). The query's sort left them in the order it met them, and the
    first card is the one a user clicks."""
    rows = [_row("g-z", "DEUTSCHE BANK AG", "DB"), _row("g-a", "DEUTSCHE BANK AG", "DE000DB9")]
    assert [c["ticker"] for c in _loaded(rows).search("deutsche bank", 10)] == ["DB", "DE000DB9"]


def test_the_limit_is_respected():
    assert len(_loaded().search("a", 2)) == 2


def test_nothing_matches_nothing():
    assert not _loaded().search("zzzz-no-such-company", 10)


# ── loading ────────────────────────────────────────────────────
def test_before_its_first_load_the_directory_does_not_pretend_to_know():
    """None, not []: an empty answer would read as "no listed company is
    called that", and the caller asks the graph instead."""
    assert ListedCompanies().search("Apple", 10) is None


def test_a_load_reads_the_listings_once():
    graph = _Graph(ROWS)
    directory = ListedCompanies()
    assert directory.refresh(graph) == 6, "six companies, nine listings"
    assert len(graph.statements) == 1
    assert "LISTED_AS" in graph.statements[0]


def test_a_failed_refresh_keeps_the_last_good_copy():
    directory = _loaded()
    try:
        directory.refresh(_Graph(RuntimeError("neo4j unavailable")))
    except RuntimeError:
        pass
    assert directory.search("Apple", 10)[0]["ticker"] == "AAPL"


def test_a_refresh_replaces_what_was_there():
    directory = _loaded()
    directory.refresh(_Graph([_row("g-new", "Apple Newco", "ANEW")]))
    assert _names(directory.search("Apple", 10)) == ["Apple Newco"]


def test_rows_without_a_name_or_ticker_do_not_break_the_load():
    rows = [*ROWS, {"gmr_id": "g-x", "name": None, "country": None, "ticker": None,
                    "exchange": None, "currency": None}]
    directory = _loaded(rows)
    assert directory.search("Apple", 10)[0]["ticker"] == "AAPL"


def test_keeping_fresh_survives_a_failing_graph():
    """The refresh loop runs for the life of the process; one bad read must
    not end it or take the API down."""
    import threading  # pylint: disable=import-outside-toplevel
    stop = threading.Event()
    calls = []

    class _Flaky(_Graph):
        def session(self):
            calls.append(1)
            if len(calls) >= 2:
                stop.set()
            return super().session()

    directory = ListedCompanies()
    directory.keep_fresh(_Flaky(RuntimeError("down")), interval_s=0, stop=stop)
    assert len(calls) >= 2
    assert directory.search("Apple", 10) is None
