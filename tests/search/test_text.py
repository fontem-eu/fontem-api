"""Words across languages: what matches what, and how well."""
import json
from pathlib import Path

import pytest

from src.search.text import (Text, best_text, fold, has_every_word, lucene_terms, quality, stem,
                             words)

CASES = json.loads((Path(__file__).parent / "search_quality.json").read_text("utf-8"))


@pytest.mark.parametrize("query,text,expected", CASES)
def test_quality_is_the_one_both_services_agree_on(query, text, expected):
    assert quality(query, text) == pytest.approx(expected, abs=0.002)


@pytest.mark.parametrize("one,other", [
    ("violações", "violação"), ("hospitais", "hospital"), ("escolas", "escola"),
    ("schools", "school"), ("Schulen", "Schule"), ("scuole", "scuola"), ("szpitale", "szpital"),
    ("болници", "болница"), ("νοσοκομεία", "νοσοκομείο"), ("sygehuse", "sygehus"),
    ("sztuczna", "sztucznej"),
])
def test_forms_of_a_word_find_each_other(one, other):
    for asked, found in ((one, other), (other, one)):
        assert words(found)[0].startswith(stem(words(asked)[0]))
        assert quality(asked, found) == pytest.approx(0.7225)


def test_a_longer_word_is_not_a_form_of_a_shorter_one():
    assert quality("hospital", "hospitality") < quality("hospital", "hospitais")


def test_a_surname_has_no_forms():
    assert quality("abramovich", "Abramovs", inflects=False) < 0.3
    assert quality("abramovich", "Roman Abramovich", inflects=False) > 0.8


def test_a_short_word_is_left_whole():
    assert stem("bank") == "bank"
    assert stem("rape") == "rape"


def test_fold_reads_every_script():
    assert fold("Škoda ŁÓDŹ Ærø Straße") == "skoda lodz aero strasse"
    assert fold("Δήμος") == fold("ΔΗΜΟΣ")


def _forms(query, **kwargs):
    return [t.forms for t in lucene_terms(query, **kwargs)]


def test_lucene_asks_for_the_word_and_for_what_starts_like_it():
    assert _forms("Violações") == [("violacoes^4", "violac*")]


def test_lucene_leaves_out_what_the_index_does_not_hold():
    assert _forms("the school of the north") == _forms("school north")
    assert not lucene_terms("the")
    assert all("(" not in f and '"' not in f for t in lucene_terms('a") OR (b') for f in t.forms)


def test_a_greek_word_is_asked_for_with_its_accent_anywhere():
    forms = _forms("ΔΗΜΟΣ")[0]
    assert {"δημοσ^4", "δήμοσ^4", "δήμος^4"} <= set(forms)


def test_cyrillic_is_asked_for_as_the_index_spells_it():
    # Lucene folds Latin letters only: "й" is "й" there, and "и" once folded.
    assert _forms("Козлодуй")[0][0] == "козлодуй^4"


def test_the_word_being_typed_matches_as_a_beginning():
    assert _forms("deutsche ba", typing=True)[1] == ("ba^4", "ba*")
    assert _forms("deutsche ba")[1] == ("ba^4",)


def test_a_script_names_its_language():
    assert [t.script for t in lucene_terms("Δήμος болница Siemens")] == ["el", "bg", None]


def test_codes_are_marked():
    assert [t.code for t in lucene_terms("prt hospital 2024")] == [True, False, True]


def test_best_text_weighs_what_kind_of_text_matched():
    score, which = best_text("rape", [Text("Recorded offences"), Text("Rape", 0.75)])
    assert (score, which) == (0.75, "Rape")
    assert best_text("rape", [Text("Population")]) == (0.0, None)


def test_every_word_in_any_form_and_order():
    assert has_every_word("lisboa águas", "Água em Lisboa")
    assert not has_every_word("lisboa porto", "Água em Lisboa")
    assert not has_every_word("", "Água em Lisboa")
