"""AMF holder tables read column by column as the page lays them out (parser v6).

The fixtures (tests/fixtures/amf/tables) are real notices whose tables v5
misread in prod (2026-12-09: 146 rows out of 0..100 or with a fractional
share count, in 37 notices). Each test names the layout it covers; the
figures are checked against the notice's own text.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from src.amf import parse as amf_parse
from src.amf.parse import fr_date, parse, possible

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "amf" / "tables"
FIGURES = ("shares", "pct_capital", "votes", "pct_votes")


def rows(numero: str, table: int = 1) -> dict[str, tuple]:
    """holder -> (shares, % capital, votes, % votes) of one table."""
    notice = parse((FIXTURES / f"{numero}.txt").read_text(encoding="utf-8"))
    return {p.holder: tuple(getattr(p, f) for f in FIGURES)
            for p in notice.positions if p.table == table}


def test_figures_win_over_a_header_that_names_them_in_another_order():
    """213C1853: "Actions, Droits de vote, % capital, % droits de vote" over
    count, %, count, % (v5 stored 2 358 958 as the % of capital)."""
    assert rows("213C1853")["Jean-Marie Magnet"] == (1179479, 26.23, 2358958, 39.03)
    assert rows("213C1853")["Total concert"] == (2311465, 51.40, 3754890, 62.13)


def test_a_title_wrapped_over_three_lines_keeps_its_place_on_the_page():
    """225C0296: "% des droits de vote" sits on the first header line, right
    of "% du capital" on the second (v5 read them in text order)."""
    assert rows("225C0296")["Maubert SA"] == (737615, 32, 1612425, 50.9)
    assert rows("225C0296", 2)["Total concert"] == (1278231, 55.4, 1839749, 64.7)


def test_a_percentage_of_capital_and_votes_in_other_words():
    """218C1214: "% en capital et droits de vote" (v5: a column of votes)."""
    assert rows("218C1214")["ICAMAP Investments S.à r.l."] == (1355115, 1.82, 1355115, 1.82)


def test_shares_and_votes_in_one_column_and_a_lone_percent():
    """206C0567: "Nombre d'actions et de droits de vote" and "%"."""
    assert rows("206C0567", 2)["Foncière"] == (121559752, 26.24, 121559752, 26.24)


def test_a_combined_title_beside_its_own_votes_column_counts_shares():
    """209C1023: "Actions et droits de / vote" next to "Droits de vote"."""
    assert rows("209C1023")["CDC (à titre direct, Fonds d’Epargne)"] == (
        2884974, 1.28, 2892659, 1.17)


def test_a_percent_sign_apart_from_its_word():
    """207C0984: "%  capital" with two spaces (v6 before the fix: five columns)."""
    assert rows("207C0984")["MGA Entertainment Inc."] == (62126, 6.80, 62126, 4.60)


def test_a_wrapped_word_far_from_its_title():
    """213C0823: "% des droits de" with "vote" alone on the next line."""
    assert rows("213C0823", 2)["Surys"] == (1080589, 19.92, 1080589, 13.38)


def test_the_ordinary_meetings_votes_beside_the_extraordinarys():
    """206C1285: six columns, votes in AGO then AGE; the AGO's are read."""
    table = rows("206C1285")
    assert table["SAS d’Ozon"] == (315869, 67.98, 631738, 71.17)
    assert table["SC du Bessey"] == (10715, 2.31, 20230, 2.28)


def test_percent_of_shares_and_a_percentage_run_into_the_next_figure():
    """218C1966: "% actions" is the % of capital; "84,06 13 428 025" (one
    space) is two cells."""
    assert rows("218C1966")["Total concert"] == (7168091, 84.06, 13428025, 90.78)


def test_a_cell_that_cannot_be_its_figure_stays_empty():
    """217C0766: "22 25" for 22,25 (v5: 2 225%); 225C0428: "-4" (a dash and
    footnote 4) is no count of votes."""
    assert rows("217C0766")["AMS Industries"] == (8105806, 19.39, 14113651, None)
    assert rows("225C0428")["Assimilation"] == (15007, 0.69, None, None)


def test_a_footnote_mark_run_into_a_count():
    """206C1222: "1 161 4804" is 1 161 480 and footnote 4."""
    assert rows("206C1222")["Accor"] == (1161480, 6.00, 1161480, 7.13)


def test_several_kinds_of_shares_leave_the_table_unread():
    """209C1559: ordinary and preference shares side by side; any one
    figure may count one kind only, so none is taken."""
    assert set(rows("209C1559").values()) == {(None, None, None, None)}


def test_a_garbled_row_stays_empty():
    """222C2267: "3 836 057 54 76,62" (a figure cut and run on); its cells do
    not fit the six columns."""
    assert rows("222C2267")["Compagnie de l’Odet 3"] == (None, None, None, None)


@pytest.mark.parametrize("numero", sorted(p.stem for p in FIXTURES.glob("*.txt")))
def test_no_table_figure_out_of_range(numero):
    """Every percentage in 0..100, every count whole and not negative."""
    for values in rows(numero).values():
        shares, pct_capital, votes, pct_votes = values
        assert all(v is None or 0 <= v <= 100 for v in (pct_capital, pct_votes)), values
        assert all(v is None or (v >= 0 and v == int(v)) for v in (shares, votes)), values


def test_a_date_that_does_not_exist_is_none():
    """207C0581 wrote "29 février 2007", 222C0203 "31 juin 2018": Postgres
    refused both notices in prod; they load without that date now."""
    assert fr_date("29 février 2007") is None
    assert fr_date("31 juin 2018") is None
    assert fr_date("29 février 2008") == "2008-02-29"


def test_possible_figures():
    """The guard every figure passes, in tables, crossings and holdings."""
    assert possible("pct_capital", 100.0) == 100.0
    assert possible("pct_capital", 2225.0) is None
    assert possible("pct_votes", -1.0) is None
    assert possible("shares", 97.489) is None
    assert possible("votes", -4.0) is None
    assert possible("shares", 0.0) == 0.0
    assert possible("shares", None) is None


def test_parser_version_moved():
    """v6 (these tables) and v7 (holder names) reread every kept notice."""
    assert amf_parse.PARSER_VERSION >= 6
