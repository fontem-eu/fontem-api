"""31 AMF notices read by hand against the parser (2026-12-09), one or two a
year from 2006 to 2026, kept as tests (tests/fixtures/amf/validated).

Each notice's text is the PDF's layout text (src.amf.text.pdf_text);
``expected.json`` holds what the notice says, as checked line by line
against the PDF: the header, the declarant (name, legal form, who controls
it), the base capital, every crossing (holder, direction, date, thresholds
of the capital and of the votes, shares, votes, both percentages), every
holding stated without a crossing, every line of the tables (holder,
footnote marks, section date, figures, total or not), the footnote numbers,
whether a declaration of intent is there, and how fully it reads.

What the review found and the parser now reads (parser v5): a letter's
"reçu …, complété …" in either order; "représentant autant de droits de
vote" (votes = shares); a footnote mark between a percentage and "des
droits de vote"; "capital composé désormais / à cette date / estimé";
thresholds in two groups ("15% du capital et 20% … du capital et des droits
de vote"); a crossing's holder from its own sentence ("Par ailleurs, A, B
et C ont déclaré …"); "en date du" as the preamble's date; "Rectificatif"
as a correction; "de droit espagnol / de l'état du Delaware" with the
form; "contrôlée par …" apart from the name; "ns" in a table; a table row
whose name wraps; "Sous total"; a holding's own date; footnotes at a page
foot with no rule, never a wrapped figure ("1 013 430 droits de vote") or
a page number.

Known and kept: 211C1448's "seuils légaux de 2/3 à 5%" (a range) is not read
as a crossing (its zero holding is); 206C1257's declarant keeps "la" before
"famille" (a family, which the graph leaves out anyway).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.amf.parse import parse

VALIDATED = Path(__file__).resolve().parent / "fixtures" / "amf" / "validated"
EXPECTED = json.loads((VALIDATED / "expected.json").read_text(encoding="utf-8"))


def _view(n) -> dict:
    """The fields expected.json freezes, from a parsed notice."""
    return {
        "numero": n.numero, "isin": n.isin, "kind": n.kind, "issuer": n.issuer, "market": n.market,
        "date": n.date, "received": n.received, "declarant": n.declarant,
        "declarant_form": n.declarant_form, "declarant_controlled_by": n.declarant_controlled_by,
        "capacity": bool(n.declarant_capacity), "base": [n.base_shares, n.base_votes],
        "crossings": [{"holder": c.holder, "direction": c.direction, "date": c.date,
                       "thresholds_capital": c.thresholds_capital,
                       "thresholds_votes": c.thresholds_votes, "applies_to": c.applies_to,
                       "figures": [c.shares, c.votes, c.pct_capital, c.pct_votes]}
                      for c in n.crossings],
        "holdings": [{"figures": [h.shares, h.votes, h.pct_capital, h.pct_votes], "date": h.date}
                     for h in n.holdings],
        "positions": [{"holder": p.holder, "footnotes": p.footnotes,
                       "section_date": p.section_date,
                       "figures": [p.shares, p.pct_capital, p.votes, p.pct_votes],
                       "total": p.is_total}
                      for p in n.positions],
        "footnotes": sorted(n.footnotes), "intent": bool(n.intent), "status": n.status}


def test_the_sample_spans_the_years():
    """At least one notice a year from 2006 to 2026."""
    years = {int("20" + numero[1:3]) for numero in EXPECTED}
    assert set(range(2006, 2027)) <= years
    assert len(EXPECTED) >= 30


@pytest.mark.parametrize("numero", sorted(EXPECTED))
def test_a_validated_notice_reads_as_checked(numero):
    """The parser reads the notice exactly as it was checked by hand."""
    text = (VALIDATED / f"{numero}.txt").read_text(encoding="utf-8")
    assert _view(parse(text)) == EXPECTED[numero]


@pytest.mark.parametrize("numero,holder,pct", [
    ("209C0407", "Messieurs Henri Tranduc, Serge Villard, Philippe Broussard et Thierry Richli "
                 "et la société EMS Finance", 58.4),
    ("207C1441", "le concert formé entre la société Raspor Holding & Finanz AG, M. Jean Veillon "
                 "et M. Patrick Liddell", 21.52),
])
def test_a_concerts_crossing_is_the_concerts_not_the_declarants(numero, holder, pct):
    """The review's one wrong figure-holder pairing: a concert's total was
    given to the declarant (EMS Finance at 58.40% instead of 54.12%)."""
    crossing = next(c for c in EXPECTED[numero]["crossings"] if c["figures"][2] == pct)
    assert crossing["holder"] == holder
