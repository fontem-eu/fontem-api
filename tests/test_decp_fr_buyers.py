"""Which TED buyer is which French legal entity, by shared contracts."""

import datetime as dt
from collections import Counter

import pytest
from fontem_event_schemas import validate

from src.etl import decp_fr_buyers as b
from src.etl import load_decp_fr as d
from src.etl.decp_fr_values import fold
from src.etl.dry_run_log import DryRunEventLog
from tests.decp_fr_rows import BUYER, version
from tests.test_load_decp_fr import _Driver, _parquet

PARIS = BUYER[:9]
TITLES = [f"Réfection de la chaussée du boulevard numéro {n} du périphérique" for n in "abcd"]


def _ted(name="Ville de Paris", siren=None, titles=(), authority="ted-57038"):
    return b.TedBuyer(authority, name, siren,
                      [(fold(t), dt.date.fromisoformat(day)) for t, day in titles])


@pytest.mark.parametrize("buyer,votes,linked", [
    (_ted(), {PARIS: 2}, True),                                  # two contracts, the same name
    (_ted(), {PARIS: 1}, False),
    (_ted("Direction des achats"), {PARIS: 5}, False),           # nothing in the name
    (_ted("Direction des achats"), {PARIS: 25}, True),           # but that many settle it
    (_ted("SPL PariSeine"), {PARIS: 15}, False),
    (_ted(), {PARIS: 3, "130025745": 2}, False),                 # two buyers share its titles
    (_ted(siren=PARIS), {PARIS: 9}, False),                      # TED says so itself
    (_ted(siren="778151944"), {PARIS: 9}, True),                 # a mistyped number
    (_ted("Paris Habitat", siren="778151944"), {PARIS: 9}, False),
    (_ted(), {}, False)])
def test_when_shared_contracts_settle_a_buyer(buyer, votes, linked):
    link = b.verdict(buyer, Counter(votes), {PARIS: "Ville de Paris"})
    assert (link is not None) is linked
    if linked:
        assert (link.siren, link.shared) == (PARIS, votes[PARIS])


def test_numerals_that_contradict_each_other():
    one = _ted("Université Paris 1 Panthéon-Sorbonne")
    names = {"197517188": "Université Paris II Panthéon Assas", PARIS: "Université Paris I"}
    assert b.verdict(one, Counter({"197517188": 12}), names) is None
    assert b.verdict(one, Counter({PARIS: 12}), names) is not None


def test_a_title_counts_for_its_buyer_at_the_right_time_only():
    buyer = _ted(titles=[(TITLES[0], "2024-05-01"), (TITLES[1], "2027-05-01"),
                         ("Voirie", "2024-05-01"), (TITLES[2], "2024-05-01")])
    where = {fold(TITLES[0]): [(PARIS, dt.date(2024, 3, 1))],
             fold(TITLES[1]): [(PARIS, dt.date(2024, 3, 1))],
             fold(TITLES[2]): [(PARIS, dt.date(2024, 3, 1)), ("130025745", dt.date(2024, 3, 2))]}
    assert b.evidence(buyer, where) == {PARIS: 1}
    assert b.titles_wanted([buyer]) == {fold(t) for t in TITLES[:3]}


@pytest.fixture(name="decp")
def _decp(tmp_path):
    path = tmp_path / "decp.parquet"
    nobody = version("24M9", objet=f"{TITLES[0]} - Lot 2", acheteur_id=None, uid="24M9_45")
    _parquet(path, [nobody, *(version(f"24M{n}", objet=f"{title} - Lot 1 : voirie")
                              for n, title in enumerate(TITLES))])
    return path


def test_a_run_links_a_buyer_once(decp, tmp_path):
    buyers = [_ted(titles=[(t, "2024-05-01") for t in TITLES]),
              _ted("Ville de Lyon", authority="ted-lyon",
                   titles=[("Autre chose, bien plus longue que cela", "2024-05-01")]),
              _ted(titles=[(t, "2024-05-01") for t in TITLES], authority="settled")]
    state = d.State(None, tmp_path)
    state.save("buyers", {BUYER: "settled"})
    log = DryRunEventLog()
    counts = d.link_buyers(decp, buyers, state, d.Emitter(log))
    assert counts == {"buyers identified": 1, "buyers linked": 1}
    event = log.sample[0]
    validate("AssertSameAs", 1, event["payload"])
    assert event["payload"]["a_iri"].endswith("Authority/ted-57038")
    assert event["payload"]["b_iri"].endswith("Authority/settled")
    assert event["payload"]["method"] == b.METHOD

    again = DryRunEventLog()
    assert d.link_buyers(decp, buyers, state, d.Emitter(again)) == {"buyers identified": 1}
    assert again.total == 0


def test_a_buyer_decp_does_not_hold_here_is_left_alone(decp, tmp_path):
    """A slice has the file's every title, and only its own buyers."""
    buyers = [_ted(titles=[(t, "2024-05-01") for t in TITLES])]
    log = DryRunEventLog()
    assert not d.link_buyers(decp, buyers, d.State(None, tmp_path), d.Emitter(log))


def test_the_graphs_ted_buyers():
    """256 pages of authorities, the canned row in each."""
    row = {"id": "a", "name": None, "number": "57038",
           "bought": [["Voirie  été", "2024-05-01T00:00"]]}
    found = d.load_ted_buyers(_Driver([row]))
    assert len(found) == 256
    assert (found[0] == b.TedBuyer("a", "", None,
                                                        [("voirie ete", dt.date(2024, 5, 1))]))
