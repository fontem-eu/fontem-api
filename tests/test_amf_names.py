"""AMF holder names as the graph takes them (parser v7, src/amf/graph.py).

Prod's first full load (2026-12-09) minted about 500 holders whose names
were sentences ("Par les mêmes courriers, la société …"), carried footnote
marks ("Natixis1", "Christian Dior2&"), addresses, figures from a table row
run into them, or named several holders at once. The fixtures
(tests/fixtures/amf/names) are real notices; the strings in the unit tests
are names prod holds.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from src.amf import graph
from src.amf.parse import Notice, parse

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "amf" / "names"
FIGURES = ("shares", "pct_capital", "votes", "pct_votes")


def notice(numero: str) -> Notice:
    """A fixture notice, parsed."""
    return parse((FIXTURES / f"{numero}.txt").read_text(encoding="utf-8"))


def row(n: Notice, holder: str) -> tuple:
    """(shares, % capital, votes, % votes) of the first table line naming holder."""
    position = next(p for p in n.positions if p.holder == holder)
    return tuple(getattr(position, f) for f in FIGURES)


# ---------------------------------------------------------------------------
# The parser
# ---------------------------------------------------------------------------

def test_a_footnote_mark_after_a_space_and_in_a_column_of_its_own():
    """220C4062: "Christian Dior 1" in the text is Christian Dior and note 1;
    in the table the mark stands in a column of its own ("Christian Dior   1
    208 212 746 …"), which left the row unread."""
    n = notice("220C4062")
    assert [c.holder for c in n.crossings] == ["Christian Dior"]
    assert n.crossings[0].holder_form == "la société européenne"
    assert row(n, "Christian Dior") == (208212746, 41.25, 416034096, 56.45)
    assert row(n, "Financière Agache") == (8951377, 1.77, 16973187, 2.30)
    assert 1 in next(p for p in n.positions if p.holder == "Christian Dior").footnotes


def test_a_row_whose_figures_run_together_is_a_row_of_its_own():
    """210C0052: "Magelio 291 514 10,80" (one space apart) was read as the end
    of Truffle Capital's name; it is Magelio's row, without figures."""
    n = notice("210C0052")
    assert [p.holder for p in n.positions] == ["Truffle Capital", "Magelio", "Total concert"]
    assert row(n, "Truffle Capital") == (1351697, 50.06, 1351697, 50.06)
    assert row(n, "Magelio") == (None, None, None, None)


def test_a_declarant_whose_sentence_goes_on():
    """214C0451: "Amundi Group1 a informé l'Autorité des marchés financiers
    qu'elle n'avait pas franchi …" declares Amundi Group."""
    assert notice("214C0451").declarant == "Amundi Group"


def test_soft_hyphen_bullets():
    """215C0743: the subjects follow a soft hyphen ("\\xad la société J.P.J.S")."""
    n = notice("215C0743")
    assert (n.declarant, n.declarant_form) == ("J.P.J.S", "la société")
    assert [c.holder for c in n.crossings] == ["J.P.J.S", "Compagnie Financière Industrielle"]


def test_par_les_memes_courriers_is_not_a_name():
    """225C1634: "Par les mêmes courriers, la société The Goldman Sachs
    International a déclaré …"."""
    n = notice("225C1634")
    assert {c.holder for c in n.crossings} == {"The Goldman Sachs International"}
    assert {c.holder_form for c in n.crossings} == {"la société"}


# ---------------------------------------------------------------------------
# The names nodes take
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,name", [
    ("Par les mêmes courriers, la société The Goldman Sachs Group, Inc",
     "The Goldman Sachs Group, Inc"),
    ("Par un second courrier reçu le 29 août 2025, la société J.P. Morgan Chase & Co",
     "J.P. Morgan Chase & Co"),
    ("A cette occasion, la société Amy SAS", "Amy SAS"),
    ("\xad la société Compagnie Financière Industrielle", "Compagnie Financière Industrielle"),
    ("C) a- La société Groupe Industriel Marcel Dassault", "Groupe Industriel Marcel Dassault"),
    ("Crédit Industriel et Commercial1&", "Crédit Industriel et Commercial"),
    ("Otus Capital Management Limited1", "Otus Capital Management Limited"),
    ("Butler Management Ltd8 (BML)", "Butler Management Ltd"),
    ("VESA Equity Investment S.à r.l1", "VESA Equity Investment S.à r.l"),
    ("Invus Public Equities1, L.P", "Invus Public Equities, L.P"),
    ("Qatar Holding LLC1 , Al Dafna Street , Al Dafna , Doha, Etat du Qatar)",
     "Qatar Holding LLC"),
    ("The Goldman Sachs Group, Inc (Corporation Trust Center,1209 Orange Street",
     "The Goldman Sachs Group, Inc"),
    ("Bpifrance Investissement (en sa qualité de société de gestion du fonds",
     "Bpifrance Investissement"),
    ("Amiral Gestion1 103 rue de Grenelle", "Amiral Gestion"),
    ("Fonds Stratégique de Participations1, société d’investissement professionnelle",
     "Fonds Stratégique de Participations"),
    ("CRFP 16 qu’elle contrôle, les seuils de 5%", "CRFP 16"),
    ("BPI Groupe, établissement public à caractère industriel et commercial", "BPI Groupe"),
    ("Foncière, Financière et de Participations", "Foncière, Financière et de Participations"),
    ("État français, représenté par l’Agence des participations de l’État", "État français"),
    ("FCPI Alto Innovation 3", "FCPI Alto Innovation 3"),
    ("Il est précisé que la société Sofiouest n’a franchi aucun seuil", "Sofiouest"),
    ("Total S.A.", "Total S.A"),
    ("UBS AG London Branch", "UBS AG London Branch"),
    ("M. de Salaberry", "de Salaberry"),
])
def test_a_holder_named_as_prod_held_it_is_cleaned(raw, name):
    """The name without preamble, mark, address or role; real numbers stay."""
    assert graph.clean_holder(raw, "la société")[0] == name


@pytest.mark.parametrize("raw", [
    "Ce franchissement de seuils résulte de l’acquisition hors marché par ACF I Investment Sàrl",
    "Au total, Global Resorts a par conséquent acquis, selon les modalités décrites ci-dessus",
    "Les sociétés D&P PME IV et Effi-Invest I",
    "A cette occasion, chacune des sociétés Akir Participations et Akir Investments",
    "Société Générale, Hodefi1 et CaixaBank SA",
    "Caisse Nationale des Caisses d’Epargne et de Prévoyance , MACIF , MAIF et Nexity",
    "Truffle Capital Magelio 291 514 10,80",
    "Paprec Holding détention par assimilation",
    "M. et Madame Bernard Kraeutler",
    "- dont Financière Agache",
    "Groupe familial Arnault",
    "« Groupe B »",
    "Box 32-3330 AA Zwijndrecht, Pays-Bas)",
    "Bpifrance Participations SA Bpifrance Investissement",
    "Morgan Stanley & Co. LLC Total Morgan Stanley",
    "Total Amundi Group SA",
])
def test_what_is_not_one_holder_is_no_node(raw):
    """Sentences, lists, families, figures, remainders: SQL only."""
    assert graph.clean_holder(raw, "la société") == (None, None)


def test_a_company_named_groupe_is_a_holder():
    """206C1478: Groupe Industriel Marcel Dassault holds 39.39 %; "Groupe" was
    taken for a group of holders and the stake never reached the graph."""
    n = notice("206C1478")
    gimd = next(p for p in n.positions if p.holder == "Groupe Industriel Marcel Dassault")
    assert graph.clean_holder(gimd.holder) == ("Groupe Industriel Marcel Dassault", "company")
    assert graph.clean_holder("Total groupe familial Dassault") == (None, None)


def test_the_holder_key_ignores_case_accents_and_a_french_form():
    """One holder however spelt; other words, and a foreign form's country,
    still tell two apart."""
    key = graph.holder_key
    assert key("FINANCIERE AGACHE") == key("Financière Agache SA") == key("Financière Agache")
    assert key("Agache") == key("Agache SCA") != key("Financière Agache")
    assert key("BlackRock, Inc.") == key("BlackRock Inc")
    assert key("J.P. Morgan") == key("JPMorgan")
    assert key("Goldman Sachs Asset Management B.V") != key("Goldman Sachs Asset Management L.P")
    assert key("Altice France Bis S.à r.l") == key("Altice France bis S.à.r.l")
    assert key("Apax Partners SA") == key("Apax Partners") != key("Apax Partners SNC")
    assert key("Point72 Asset Management L.P") != key("Point72 Asset Management, LLC")
    assert key("Wendel SA") == key("Wendel SE")


def test_one_minted_node_for_every_spelling():
    """A holder minted from "FINANCIERE AGACHE" in one run and from
    "Financière Agache SA" in another is one node."""
    def stake(name):
        return graph.Stake(isin="FR0000121014", issuer="LVMH", holder=name, person=False,
                           country="FRA", shares=None, votes=None, pct_capital=7.0,
                           pct_votes=None, as_of="2026-01-01", notice="226C0001", basis="crossing")
    assert graph.minted_holder_id(stake("FINANCIERE AGACHE")) == \
        graph.minted_holder_id(stake("Financière Agache SA"))
    assert graph.minted_holder_id(stake("Agache")) != \
        graph.minted_holder_id(stake("Financière Agache"))
