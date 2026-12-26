"""sanctions_regimes: EU sanctions regimes from the Sanctions Map, their
acts from the CELLAR mirror. The regimes are real entries of the map's
API (2026-10-29)."""
from __future__ import annotations

import json
from pathlib import Path

from src.etl.legislative import sanctions_regimes as sr

REGIMES = {r["id"]: r for r in json.loads(
    (Path(__file__).parent / "fixtures" / "sanctions_map_regimes.json").read_text())["data"]}


def test_basic_acts_are_what_the_consolidated_texts_consolidate():
    """Russia: the map links the consolidated Decision 2014/512 and
    Regulation 833/2014, and two corrigenda of amendments not yet
    consolidated, which are not basic acts."""
    celexes, elis = sr.basic_act_refs(REGIMES[26])
    assert celexes == {"32014D0512", "32014R0833"}
    assert elis == set()


def test_a_dated_eli_names_its_act():
    """Venezuela's links are ELIs of consolidated versions."""
    celexes, elis = sr.basic_act_refs(REGIMES[44])
    assert celexes == set()
    assert elis == {"http://data.europa.eu/eli/reg/2017/2063/oj",
                    "http://data.europa.eu/eli/dec/2017/2074/oj"}


def test_an_eli_with_a_same_number_suffix_keeps_it():
    """Tunisia's Decision is 2011/72(1): another act of 2011 has number 72."""
    _, elis = sr.basic_act_refs(REGIMES[33])
    assert "http://data.europa.eu/eli/dec/2011/72(1)/oj" in elis


def test_a_regime_without_legal_acts_has_no_basic_acts():
    """China's 1989 regime is a declaration, with no act on the map."""
    assert sr.basic_act_refs(REGIMES[10]) == (set(), set())


def test_regime_props():
    russia = sr.regime_props(REGIMES[26], "2026-10-29")
    assert russia["country"] == "RUS"
    assert russia["thematic"] is False
    assert russia["url"] == "https://www.sanctionsmap.eu/#/main/details/26"
    assert russia["adopted_by"] == "EU"
    chemical = sr.regime_props(REGIMES[46], "2026-10-29")
    assert chemical["country"] is None
    assert chemical["thematic"] is True


class _Session:
    def __init__(self, log):
        self.log = log

    def run(self, query, **params):
        self.log.append((query, params))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Driver:
    def __init__(self):
        self.log = []

    def session(self):
        return _Session(self.log)


def _mirror(query):
    """The mirror's answers for Russia's regime: its basic acts, the 6th
    package, and a notice CDM also links (CELEX sector 5, not a legal act)."""
    if "resource_legal_eli" in query and "VALUES ?e" in query:
        return []
    if "VALUES ?p" in query:
        cdm = "http://publications.europa.eu/ontology/cdm#"
        return [
            {"target": "32014R0833", "relation": cdm + "resource_legal_amends_resource_legal",
             "celex": "32022R0879", "date": "2022-06-03", "in_force_from": "2022-06-04",
             "rtype": "http://publications.europa.eu/resource/authority/resource-type/REG",
             "author": "http://publications.europa.eu/resource/authority/corporate-body/CONSIL",
             "eli": "http://data.europa.eu/eli/reg/2022/879/oj",
             "title": "Council Regulation (EU) 2022/879"},
            {"target": "32014R0833", "relation": cdm + "resource_legal_based_on_resource_legal",
             "celex": "52022XC0603(01)", "date": "2022-06-03"},
        ]
    return [{"celex": "32014R0833", "date": "2014-07-31",
             "rtype": "http://publications.europa.eu/resource/authority/resource-type/REG"},
            {"celex": "32014D0512", "date": "2014-07-31"}]


def test_materialize_writes_the_regime_its_country_and_its_acts(monkeypatch):
    monkeypatch.setattr(sr, "fetch_regimes", lambda: [REGIMES[26]])
    monkeypatch.setattr(sr, "sparql", lambda endpoint, query: _mirror(query))
    driver = _Driver()
    stats = sr.materialize_sanctions("http://mirror/sparql", driver)
    assert stats == {"regimes": 1, "without_acts": 0, "acts": 1}

    regime = next(p for q, p in driver.log if "MERGE (r:SanctionsRegime" in q)
    assert regime["p"]["country"] == "RUS"
    assert regime["p"]["basic_acts"] == ["32014D0512", "32014R0833"]
    basics = next(p for q, p in driver.log if "ESTABLISHED_BY" in q)
    assert sorted(a["celex"] for a in basics["acts"]) == ["32014D0512", "32014R0833"]
    amends = next(p for q, p in driver.log if "[e:AMENDS]" in q)
    [row] = amends["rows"]
    assert row["target"] == "32014R0833"
    assert row["act"]["resource_type"] == "REG"
    assert row["act"]["author"] == "CONSIL"
    assert row["act"]["date_entry_into_force"] == "2022-06-04"
    assert not any("[e:BASED_ON]" in q for q, _ in driver.log)   # the notice is not an act
