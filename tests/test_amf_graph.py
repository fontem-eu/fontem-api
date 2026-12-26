"""AMF holdings into the graph (src/amf/graph.py): names typed with few
false links, each holder's latest stake, and a run that emits only what
changed."""
from __future__ import annotations

# pylint: disable=redefined-outer-name

import hashlib
import json
from dataclasses import asdict, replace

import pytest

from src.amf import graph
from src.etl.registers.common import MemoryState


@pytest.mark.parametrize("raw,about,expected", [
    ("Agache", "la société en commandite par actions", ("Agache", "company")),
    ("BlackRock, Inc.", None, ("BlackRock, Inc", "company")),
    ("M. Bernard Arnault", None, ("Bernard Arnault", "person")),
    ("Mme Delphine Arnault", None, ("Delphine Arnault", "person")),
    ("Famille Arnault", None, (None, None)),
    ("Total groupe familial Arnault", None, (None, None)),
    ("le concert composé des sociétés X et Y", None, (None, None)),
    ("Monsieur Marc Rebouah et les membres de sa famille", None, (None, None)),
    ("agissant pour le compte de clients", None, (None, None)),
    ("de droit luxembourgeois Jakyval", None, (None, None)),
    ("Alban Huvé", None, ("Alban Huvé", None)),               # no sign either way: SQL only
    ("Prigest, agissant pour le compte du fonds Valfrance", "la société anonyme",
     ("Prigest", "company")),
    ("Morgan Stanley, Corporation Trust Centre, 1209 Orange Street",
     "la société de droit américain", ("Morgan Stanley", "company")),
    ("Morgan Stanley", None, ("Morgan Stanley", None)),         # the notice's form types it
    ("Autorité des marchés financiers a été informée", None, (None, None)),
])
def test_holders_are_typed_with_few_false_links(raw, about, expected):
    """A company needs a sign of one, a person a title; the rest stays in SQL."""
    assert graph.clean_holder(raw, about) == expected


def test_one_holder_written_two_ways_is_one_key():
    """'BlackRock, Inc.' and 'BlackRock Inc', 'J.P. Morgan' and 'JP Morgan',
    are the same node."""
    assert graph.holder_key("BlackRock, Inc.") == graph.holder_key("BlackRock Inc")
    assert graph.holder_key("J.P. Morgan Chase & Co") == graph.holder_key("JP Morgan Chase & Co")
    assert graph.holder_key("JPMorgan Chase & Co.") == graph.holder_key("JP Morgan Chase & Co")


@pytest.mark.parametrize("about,country", [
    ("la société de droit suisse UBS Group AG", "CHE"),
    ("la société de droit des Iles Caïmans JD.com, Inc.", "CYM"),
    ("société de droit de l’Etat du Delaware", "USA"),
    ("Société de droit luxembourgeois contrôlée par M. X", "LUX"),
    ("Société anonyme contrôlée par Agache SCA", "FRA"),
    ("41 avenue Montaigne, 75008 Paris", None),
    (None, None),
])
def test_the_country_a_form_says(about, country):
    """'de droit suisse' -> CHE; a French form -> FRA; else unknown."""
    assert graph.country_of(about) == country


def _row(holder, as_of, nid, basis="crossing", pc=5.0,  # pylint: disable=too-many-arguments,too-many-positional-arguments
         about=None, isin="FR0000121014"):
    return (isin, "LVMH", holder, about, 100.0, 100.0, pc, pc, as_of, f"N{nid}", nid, basis)


def test_the_latest_stake_wins():
    """Per holder and company: the latest date, then the later notice, then
    a crossing over a table line."""
    rows = [_row("Agache", "2024-01-01", 1, pc=7.0, about="société"),
            _row("Agache", "2026-11-20", 3, pc=7.28, about="société"),
            _row("Agache", "2026-11-20", 3, basis="table", pc=7.3, about="société"),
            _row("Agache", "2025-06-01", 2, pc=6.0, about="société"),
            _row("Famille Arnault", "2026-11-20", 3, basis="table")]
    [stake] = graph.latest_stakes(rows)
    assert (stake.holder, stake.pct_capital, stake.notice, stake.basis) == (
        "Agache", 7.28, "N3", "crossing")


def _ends(*rows):
    """holder -> the date its stake ended, or None."""
    return {s.holder: s.ended for s in graph.latest_stakes(rows)}


def test_a_stake_a_later_one_leaves_no_room_for_has_ended():
    """LaCie: Diversita sold to Seagate and declared nothing more."""
    assert _ends(_row("Diversita", "2006-03-27", 1, pc=57.88, about="société"),
                 _row("Moneta", "2010-01-04", 2, pc=4.9, about="société"),
                 _row("Seagate", "2013-12-02", 3, pc=95.04, about="société"),
                 _row("Amiral", "2014-06-02", 4, pc=3.0, about="société"),
                 _row("Other", "2005-01-01", 5, pc=80.0, about="société", isin="FR0000000001")
                 ) == {"Diversita": "2013-12-02", "Moneta": None, "Seagate": None,
                       "Amiral": None, "Other": None}


def test_notices_about_one_sale_are_left_for_a_reader():
    assert set(_ends(_row("Belvédère", "2006-05-30", 1, pc=98.63, about="société"),
                     _row("Duke Street", "2006-06-06", 2, pc=69.3, about="société")
                     ).values()) == {None}


def test_a_person_may_hold_through_the_company_that_declares_later():
    """Alain Mérieux, then TSGH, at Transgene; a small stake is not control."""
    later = _row("TSGH", "2024-07-30", 3, pc=69.11, about="société")
    assert _ends(_row("M. Alain Mérieux", "2016-11-10", 1, pc=60.05), later
                 )["Alain Mérieux"] is None
    assert _ends(_row("M. Jean Martin", "2016-11-10", 1, pc=40.0),
                 _row("M. Paul Durand", "2020-01-02", 2, pc=70.0))["Jean Martin"] == "2020-01-02"
    assert _ends(_row("M. Jean Martin", "2016-11-10", 1, pc=24.0),
                 _row("Acquéreur", "2020-01-02", 2, pc=80.0, about="société")
                 )["Jean Martin"] == "2020-01-02"


def test_an_ended_stake_is_told_so_and_the_others_digest_is_as_before():
    old, new = graph.latest_stakes([
        _row("Diversita", "2006-03-27", 1, pc=57.88, about="société"),
        _row("Seagate", "2013-12-02", 3, pc=95.04, about="société")])
    _, payload = graph.edge_event(old, "h", "c")
    assert payload["valid_to"] == "2013-12-02"
    assert payload["properties"]["current"] is False
    assert payload["properties"]["pct_capital"] == 57.88
    assert old.digest() != replace(old, ended=None).digest()
    said = {k: v for k, v in asdict(new).items() if k != "ended"}
    assert new.digest() == hashlib.sha256(
        json.dumps(said, sort_keys=True, default=str).encode()).hexdigest()


class FakeSinks:
    """Records what a run emits; resolves known names, mints the rest."""

    def __init__(self, known=None, listed=None):
        self.events: list[tuple[str, str, dict]] = []
        self.known = known or {}
        self.listed_isins = listed or {}
        self.checkpoints = 0

    def sinks(self) -> graph.Sinks:
        """As the loader wires them."""
        return graph.Sinks(resolve=self.resolve, listed=self.listed, emit=self.emit,
                           checkpoint=self.checkpoint)

    def resolve(self, org):
        """An existing id, or a minted one."""
        if org.name in self.known:
            return self.known[org.name], False
        return f"minted:{org.name}", True

    def listed(self, isins):
        """ISIN -> company."""
        return {i: self.listed_isins[i] for i in isins if i in self.listed_isins}

    def emit(self, event_type, iri, payload):
        """Record."""
        self.events.append((event_type, iri, payload))

    def checkpoint(self):
        """Count."""
        self.checkpoints += 1


def _stakes():
    return graph.latest_stakes([
        _row("Agache", "2026-11-20", 3, pc=7.28, about="la société en commandite par actions"),
        _row("Christian Dior", "2026-11-20", 3, basis="table", pc=42.48,
             about="Société anonyme contrôlée par Agache SCA"),
        _row("M. Bernard Arnault", "2026-11-20", 3, basis="table", pc=0.5),
        _row("Prigest", "2010-12-17", 4, pc=0.0, about="la société anonyme",
             isin="FR0000077844")])


def test_a_run_emits_holders_issuers_and_edges():
    """The issuer by ISIN; a known holder resolved, an unknown one minted, a
    person keyed by name; one OWNS edge each, with the figures."""
    fake = FakeSinks(known={"Christian Dior": "dior-id"},
                     listed={"FR0000121014": "lvmh-id"})
    out = graph.run(_stakes(), MemoryState(), fake.sinks())
    assert (out["emitted"], out["issuers_listed"], out["issuers_minted"]) == (4, 1, 1)
    assert (out["holders_found"], out["holders_minted"], out["persons"]) == (1, 2, 1)
    edges = {e[2]["src_iri"].rsplit("/", 1)[1]: e[2] for e in fake.events
             if e[0] == "UpsertRelationship"}
    dior = edges["dior-id"]
    assert dior["dst_iri"].endswith("/Company/lvmh-id")
    assert dior["predicate"] == "owns"
    assert dior["properties"]["pct_capital"] == 42.48
    assert dior["properties"]["notice"] == "N3"
    assert dior["properties"]["current"] is True
    assert dior["properties"]["source_dataset"] == "amf-bdif"
    assert any(e[0] == "UpsertPerson" and e[2]["name"] == "Bernard Arnault" for e in fake.events)


def test_a_stake_sold_down_to_nothing_ends_the_edge():
    """Prigest at 0%: the edge says so, and ends at that date."""
    fake = FakeSinks()
    stakes = _stakes()
    graph.run(stakes, MemoryState(), fake.sinks())
    prigest = graph.minted_holder_id(next(s for s in stakes if s.holder == "Prigest"))
    [edge] = [e[2] for e in fake.events if e[0] == "UpsertRelationship"
              and e[2]["src_iri"].endswith(prigest)]
    assert edge["properties"]["current"] is False
    assert edge["valid_to"] == "2010-12-17"


def test_an_unchanged_stake_is_not_emitted_again():
    """The second run over the same stakes emits nothing; a changed one is
    emitted again."""
    state = MemoryState()
    graph.run(_stakes(), state, FakeSinks(listed={"FR0000121014": "lvmh-id"}).sinks())
    again = FakeSinks(listed={"FR0000121014": "lvmh-id"})
    assert graph.run(_stakes(), state, again.sinks())["unchanged"] == 4
    assert not again.events
    moved = _stakes()
    moved[0] = graph.Stake(**{**moved[0].__dict__, "pct_capital": 9.0})
    later = FakeSinks(listed={"FR0000121014": "lvmh-id"})
    assert graph.run(moved, state, later.sinks())["emitted"] == 1


class FakeRecord(dict):
    """A neo4j Record stand-in."""


class FakeSession:  # pylint: disable=too-few-public-methods
    """Answers the ISIN query."""

    def __init__(self, rows):
        self.rows = rows

    def run(self, query, **params):  # pylint: disable=unused-argument
        """The rows."""
        return [FakeRecord(r) for r in self.rows]


def test_an_isin_listed_twice_prefers_the_company_with_an_lei():
    """Two companies under one ISIN: the one GLEIF knows."""
    session = FakeSession([{"isin": "FR1", "gid": "a", "has_lei": False},
                           {"isin": "FR1", "gid": "b", "has_lei": True},
                           {"isin": "FR2", "gid": "c", "has_lei": False}])
    assert graph.isins_in_graph(session, ["FR1", "FR2"]) == {"FR1": "b", "FR2": "c"}


def test_an_unnamed_issuer_the_graph_does_not_list_waits():
    """No listing and no name in the notice: nothing is resolved or minted,
    and the stake is not remembered, so the next run tries again."""
    stake = graph.latest_stakes([("FR0010481960", None, "Agache", "société", 1.0, 1.0, 5.0, 5.0,
                                  "2026-11-19", "226C2107", 9, "crossing")])
    fake, state = FakeSinks(), MemoryState()
    out = graph.run(stake, state, fake.sinks())
    assert (out["emitted"], out["issuers_unknown"]) == (0, 1)
    assert not fake.events
    assert graph.run(stake, state, FakeSinks().sinks())["unchanged"] == 0


def test_an_unlisted_issuer_is_keyed_by_its_isin():
    """Minted from the notice's name, but identified by the ISIN: the same
    node whatever name a later notice gives."""
    stakes = graph.latest_stakes([
        ("FR00140059B5", "AUDACIA", "Gravitation", "société", 1.0, 1.0, 39.73, 39.73,
         "2026-11-03", "226C2177", 9, "crossing")])
    fake = FakeSinks()
    graph.run(stakes, MemoryState(), fake.sinks())
    [company] = [e for e in fake.events
                 if e[0] == "UpsertCompany" and e[2].get("name") == "AUDACIA"]
    assert company[2]["gmr_id"] == graph.issuer_id("FR00140059B5")
