"""load_conflicts: UCDP conflicts and COW territorial changes, with their
countries resolved through the countrycode codelist.

The fixtures are rows cut from the real files: the codelist at the pinned
commit, UCDP/PRIO ACD 26.1 and COW Territorial Change v6.
"""
from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from pathlib import Path

import pytest
from fontem_event_schemas import validate

from src.etl import load_conflicts as lc

FIXTURES = Path(__file__).parent / "fixtures" / "conflicts"


@pytest.fixture(name="crosswalk")
def _crosswalk():
    return lc.Crosswalk.from_csv((FIXTURES / "codelist.csv").read_text(encoding="utf-8"))


def _acd_rows():
    with open(FIXTURES / "ucdp_acd.csv", encoding="utf-8") as f:
        return list(csv.DictReader(f))


@pytest.fixture(name="conflicts")
def _conflicts(crosswalk):
    payloads, stats = lc.conflict_payloads(_acd_rows(), crosswalk)
    return {p["conflict_id"]: p for p in payloads}, stats


def _roles(payload):
    return {(p["country"], p["side"], p["primary"]): p["years"] for p in payload["participants"]}


def test_every_conflict_is_a_valid_event(conflicts):
    by_id, stats = conflicts
    assert sorted(by_id) == [230, 249, 283, 393, 13243]
    for payload in by_id.values():
        validate("UpsertArmedConflict", 1, payload)
    assert stats["conflicts"] == 5


def test_the_war_in_ukraine_has_its_episode_and_supporting_government(conflicts):
    """Release 26.1: Russia v Ukraine, the episode that began on
    2022-02-24 still ongoing, North Korea supporting Russia from 2024."""
    war = conflicts[0][13243]
    assert war["episodes"] == [{"start_date": "2022-02-24", "start_precision": 1}]
    assert war["years"] == [2022, 2023, 2024, 2025]
    assert war["conflict_types"] == [2, 2, 2, 2]            # interstate
    assert _roles(war) == {("RUS", "A", True): [2022, 2023, 2024, 2025],
                           ("UKR", "B", True): [2022, 2023, 2024, 2025],
                           ("PRK", "A", False): [2024, 2025]}
    assert {p["country"]: p["gwno"] for p in war["participants"]} == {
        "RUS": 365, "UKR": 369, "PRK": 731}
    assert war["side_b_names"] == ["Government of Ukraine"] * 4


def test_a_supporting_government_is_a_participant_in_its_years(conflicts):
    """Georgia v South Ossetia: an armed group on side B is no country,
    and Russia supported it in 2008 only."""
    georgia = conflicts[0][393]
    assert _roles(georgia) == {("GEO", "A", True): [1992, 2004, 2008],
                               ("RUS", "B", False): [2008]}
    assert [e["start_date"] for e in georgia["episodes"]] == [
        "1992-06-08", "2004-08-19", "2008-08-12"]
    assert georgia["episodes"][2]["end_date"] == "2008-11-09"


def test_a_government_is_its_country_by_current_name(conflicts):
    """'Government of Yemen (North Yemen)' is Yemen: the codelist gives
    Gleditsch-Ward 678 to the Yemen Arab Republic, which has no ISO code,
    so the code alone would lose Yemen's war."""
    yemen = conflicts[0][230]
    assert ("YEM", "A", True) in _roles(yemen)
    assert next(p for p in yemen["participants"] if p["country"] == "YEM")["gwno"] is None


def test_names_and_codes_listed_in_different_orders_still_pair(conflicts):
    """UCDP lists 'Government of Rwanda, Government of Uganda' with codes
    '500, 517': Uganda's code first. Each government keeps its own code."""
    congo = conflicts[0][283]
    gw = {p["country"]: p["gwno"] for p in congo["participants"] if not p["primary"]}
    assert gw == {"RWA": 517, "UGA": 500}


def test_a_former_state_is_left_without_a_country(conflicts):
    by_id, stats = conflicts
    assert "Government of South Vietnam" in stats["unresolved"]
    assert not any(p["name"] == "Government of South Vietnam"
                   for p in by_id[249]["participants"])


def test_government_resolution(crosswalk):
    assert crosswalk.government("Government of Russia (Soviet Union)") == "RUS"
    assert crosswalk.government("Government of Serbia (Yugoslavia)") == "SRB"
    assert crosswalk.government("Government of Vietnam (North Vietnam)") == "VNM"
    assert crosswalk.government("Government of South Vietnam") is None
    assert crosswalk.government("Government of Czechoslovakia") is None
    assert crosswalk.government("Republic of South Ossetia") is None   # not a government


def _changes(crosswalk):
    with open(FIXTURES / "tc.csv", encoding="utf-8") as f:
        return {p["change_id"]: p for p in lc.change_payloads(list(csv.DictReader(f)), crosswalk)}


def test_territorial_changes(crosswalk):
    changes = _changes(crosswalk)
    for payload in changes.values():
        validate("UpsertTerritorialChange", 1, payload)
    crimea = changes[890]
    assert (crimea["year"], crimea["month"], crimea["procedure"]) == (2014, 3, 1)
    assert (crimea["gainer"], crimea["loser"]) == ("RUS", "UKR")
    assert crimea["area_km2"] == 27000.0
    assert crimea["population"] == 2400000
    assert crimea["military_conflict"] is True
    assert crimea["independence"] is False
    assert crimea["version"] == "6"          # the data set's, not the row's


def test_a_change_from_a_former_state_has_only_the_gainer(crosswalk):
    """Slovenia's secession from Yugoslavia (1991): Yugoslavia has no ISO
    code, so only Slovenia gets a country; the COW code and name stay."""
    slovenia = _changes(crosswalk)[840]
    assert slovenia["gainer"] == "SVN"
    assert "loser" not in slovenia
    assert slovenia["loser_code"] == 345
    assert slovenia["loser_name"] == "Yugoslavia"
    assert slovenia["procedure"] == 4
    assert slovenia["independence"] is True


def test_newest_release_is_the_highest_linked():
    html = ('<a href="https://ucdp.uu.se/downloads/ucdpprio/ucdp-prio-acd-251-csv.zip">'
            '<a href="https://ucdp.uu.se/downloads/ucdpprio/ucdp-prio-acd-261-csv.zip">'
            '<a href="https://ucdp.uu.se/downloads/ucdpprio/ucdp-prio-acd-261-dta.zip">')
    assert lc.newest_acd(html).endswith("ucdp-prio-acd-261-csv.zip")
    with pytest.raises(lc.SourceError):
        lc.newest_acd("<html>maintenance</html>")


def test_a_pinned_file_that_changed_is_refused(monkeypatch):
    """The codelist and the COW zip are pinned by checksum: a file that
    changed upstream stops the run instead of loading unreviewed data."""
    monkeypatch.setattr(lc, "_get", lambda url: b"something else")
    with pytest.raises(lc.SourceError):
        lc.load()


def _sources(monkeypatch):
    """Serve the fixtures as the four URLs; return the URLs fetched."""
    codelist = (FIXTURES / "codelist.csv").read_bytes()
    acd = io.BytesIO()
    with zipfile.ZipFile(acd, "w") as zf:
        zf.writestr("UcdpPrioConflict_v26_1.csv", (FIXTURES / "ucdp_acd.csv").read_bytes())
    tc = io.BytesIO()
    with zipfile.ZipFile(tc, "w") as zf:
        zf.writestr("tc2018.csv", (FIXTURES / "tc.csv").read_bytes())
    files = {lc.CODELIST_URL: codelist, lc.UCDP_DOWNLOADS: f'<a href="{ACD_URL}">'.encode(),
             ACD_URL: acd.getvalue(), lc.COW_TC_URL: tc.getvalue()}
    fetched = []

    def get(url):
        fetched.append(url)
        return files[url]
    monkeypatch.setattr(lc, "_get", get)
    monkeypatch.setattr(lc, "CODELIST_SHA256", hashlib.sha256(codelist).hexdigest())
    monkeypatch.setattr(lc, "COW_TC_SHA256", hashlib.sha256(tc.getvalue()).hexdigest())
    return fetched


ACD_URL = "https://ucdp.uu.se/downloads/ucdpprio/ucdp-prio-acd-261-csv.zip"


def test_load_reads_the_three_sources(monkeypatch):
    _sources(monkeypatch)
    run = lc.load()
    assert len(run.conflicts) == 5
    assert len(run.changes) == 2
    assert run.stats["acd"] == ACD_URL
    assert run.stats["changes_without_country"] == 0


def test_each_source_runs_alone(monkeypatch):
    """etl-ucdp-conflicts and etl-cow-territorial-changes are separate jobs
    with their own run records: one source's job never fetches the other."""
    fetched = _sources(monkeypatch)
    run = lc.load(("cow",))
    assert not run.conflicts
    assert len(run.changes) == 2
    assert ACD_URL not in fetched
    assert lc.UCDP_DOWNLOADS not in fetched
    fetched.clear()
    run = lc.load(("ucdp",))
    assert len(run.conflicts) == 5
    assert not run.changes
    assert lc.COW_TC_URL not in fetched


class _Batch:
    def __init__(self, sink):
        self.sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def upsert(self, event_type, *, domain, payload, iri):
        self.sink.append((event_type, domain, iri, payload))


class _Log:
    def __init__(self):
        self.events, self.producers = [], []

    def batch(self, batch_id, *, producer, chunk=1):
        assert batch_id
        assert chunk > 0
        self.producers.append(producer)
        self.events.append(("--batch--", None, None, None))
        return _Batch(self.events)

    def close(self):
        pass


def test_emit_keys_each_event_by_its_source_identifier(crosswalk):
    conflicts, _ = lc.conflict_payloads(_acd_rows(), crosswalk)
    log = _Log()
    lc.emit(log, [], conflicts, list(_changes(crosswalk).values()))
    assert log.producers == ["load_conflicts"]
    iris = {(t, iri) for t, _, iri, _ in log.events}
    assert ("UpsertArmedConflict", "http://data.fontem.eu/id/ArmedConflict/13243") in iris
    assert ("UpsertTerritorialChange", "http://data.fontem.eu/id/TerritorialChange/890") in iris
    assert {d for t, d, _, _ in log.events if t != "--batch--"} == {"conflicts"}


class _Driver:
    """Answers graph_countries with fixed codes."""

    def __init__(self, codes):
        self.codes = codes

    def session(self):
        driver = self

        class _S:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def run(self, query):
                assert "_stub IS NULL" in query     # a stub is not a country yet
                return [{"code": c} for c in driver.codes]
        return _S()

    def close(self):
        pass


def test_a_country_new_to_the_graph_is_created_before_the_events(monkeypatch):
    """The fixture's 1991 change names Slovenia; a graph that lacks it gets
    its Country, labelled from the codelist, in a batch ahead of the events,
    so the edge lands on it instead of on a stub keyed by code alone."""
    _sources(monkeypatch)
    log = _Log()
    monkeypatch.setattr(lc, "GraphDatabase", type("G", (), {
        "driver": staticmethod(lambda *a, **k: _Driver({"RUS", "UKR"}))}))
    monkeypatch.setattr(lc.EventLog, "from_env", staticmethod(lambda: log))
    monkeypatch.setenv("NEO4J_URI", "bolt://test")
    monkeypatch.setenv("NEO4J_PASSWORD", "x")
    assert lc.main(["--source", "cow"]) == 0
    kinds = [t for t, _, _, _ in log.events]
    assert kinds == ["--batch--", "UpsertTaxonomyCode", "--batch--",
                     "UpsertTerritorialChange", "UpsertTerritorialChange"]
    taxonomy = log.events[1][3]
    assert taxonomy == {"system": "country", "code": "SVN", "label": "Slovenia",
                        "label_lang": "en", "level": 0}
    assert log.events[1][2] == "http://data.fontem.eu/id/Country/SVN"


def test_no_country_batch_when_the_graph_has_them_all(monkeypatch):
    _sources(monkeypatch)
    log = _Log()
    monkeypatch.setattr(lc, "GraphDatabase", type("G", (), {
        "driver": staticmethod(lambda *a, **k: _Driver({"RUS", "UKR", "SVN"}))}))
    monkeypatch.setattr(lc.EventLog, "from_env", staticmethod(lambda: log))
    monkeypatch.setenv("NEO4J_URI", "bolt://test")
    monkeypatch.setenv("NEO4J_PASSWORD", "x")
    assert lc.main(["--source", "cow"]) == 0
    assert [t for t, _, _, _ in log.events][:2] == ["--batch--", "UpsertTerritorialChange"]
