"""The graph engine against a real Neo4j with APOC.

Runs only with SEARCH_NEO4J_TEST_URI pointing at a disposable database (it
deletes everything in it), e.g.:

    docker run -d -p 57687:7687 -e NEO4J_AUTH=neo4j/searchtest \\
        contribute.void42.internal/fontem/neo4j:5.26.31-r2
    SEARCH_NEO4J_TEST_URI=bolt://localhost:57687 pytest tests/search/test_graph_neo4j.py

Covers what a fake cannot: that the indexes are created and the queries run,
and that Lucene folds, matches and filters as text.py and graph.py assume.
"""
# pylint: disable=redefined-outer-name,missing-function-docstring
import os
from dataclasses import replace

import pytest
from neo4j import GraphDatabase

from src.data_quality.mirrored_names import sample_agrees, search_indexes
from src.etl.mirror_names import KINDS, copy_names
from src.search.graph import GraphEngine, index_statements
from src.search.model import Filters
from src.search.scoring import Near
from src.search.text import lucene_terms

URI = os.environ.get("SEARCH_NEO4J_TEST_URI")
pytestmark = pytest.mark.skipif(not URI, reason="SEARCH_NEO4J_TEST_URI not set")

_GRAPH = """
CREATE (cp:Authority {authority_id: 'cp', name: 'Comboios de Portugal', country: 'PRT',
                      nuts: 'PT170', name_en: 'Portuguese Railways'})
CREATE (epe:Company {gmr_id: 'cp-epe', name: 'CP, E.P.E.', country: 'PRT'})
CREATE (epe)-[:SAME_AS]->(cp)
CREATE (:Authority {authority_id: 'ath', name: 'Δήμος Αθηναίων', name_en: 'Municipality of Athens',
                    country: 'GRC', nuts: 'EL303'})
CREATE (:Authority {authority_id: 'aut', name: 'Amt der Landesregierung', country: 'AUT'})
CREATE (base:Contract {contract_key: 'base-pt:1', title: 'Aquisição de comboios', covered: true,
                       is_current: true, publication_date: '2026-01-10', country: 'PRT'})
CREATE (ted:Contract {contract_key: 'k1', ted_notice_id: '43688-2026', title: 'Train purchase',
                      title_pt: 'Compra de comboios', is_current: true, value_eur: 746000000.0,
                      publication_date: '2026-01-21', country: 'PRT', nuts: 'PT170', cpv: '34620000'})
CREATE (base)-[:COVERED_BY]->(ted)
CREATE (cp)-[:AWARDED]->(ted)
CREATE (:Contract {contract_key: 'k2', title: 'Reinigung der Schulen', is_current: true,
                   title_pt: 'Limpeza de escolas', publication_date: '2024-05-02', country: 'DEU',
                   nuts: 'DE212', cpv: '90910000'})
CREATE (:Contract {contract_key: 'k3', title: 'Limpeza de escolas em Évora', is_current: true,
                   publication_date: '2019-05-02', country: 'PRT', nuts: 'PT187'})
CREATE (:SanctionedEntity {entity_id: 's1', name: 'Africa Corps',
                           aliases: ['Wagner Group', 'Группа Вагнера'], designation_date: '2021-12-13'})
CREATE (db:Company {gmr_id: 'fern', name: 'DB Fernverkehr AG', country: 'DEU'})
CREATE (db)-[:HAS_WIKI]->(:WikidataItem {qid: 'Q9322', label_de: 'Deutsche Bahn',
                                         label_bg: 'Дойче Бан'})
CREATE (d:Debate {debate_id: 'd1', title_en: '12. Long term commitment to animal welfare (debate)',
                  sitting_date: '2023-03-16', report_id: 'CRE-9-2023-03-16-ITM-012'})
CREATE (:Debate {debate_id: 'd2', title_en: '10. Order of business on animals',
                 sitting_date: '2023-03-16'})
CREATE (:Speech {speech_id: 's1', text: 'Dyr er følende væsener', text_en: 'Animals are sentient',
                 speaker_name: 'Niels Fuglsang', sitting_date: '2023-03-16'})-[:MADE_IN]->(d)
CREATE (p:LegislativeProcedure {process_id: '2025-0419', label: '2025/0419(COD)',
                                title_en: 'Amending Regulation (EU) 2023/956'})
CREATE (:ParliamentVote {vote_id: 'v1', title_en: 'Carbon Border Adjustment Mechanism',
                         title_pt: 'Mecanismo de Ajustamento Carbónico Fronteiriço',
                         sitting_date: '2026-09-10'})-[:ABOUT]->(p)
CREATE (:LegalAct {celex: '32016R0679', title_en: 'General Data Protection Regulation',
                   doc_type: 'Regulation', in_force: 'true', date_document: '2016-04-27'})
"""


class _Client:
    """The driver as the app's client hands it out."""

    def __init__(self, driver):
        self.driver = driver

    def session(self, **config):
        return self.driver.session(**config)


@pytest.fixture(scope="module")
def graph():
    auth = ("neo4j", os.environ.get("SEARCH_NEO4J_TEST_PASSWORD", "searchtest"))
    with GraphDatabase.driver(URI, auth=auth) as driver:
        with driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()
            for statement in index_statements():
                session.run(statement).consume()
            session.run(_GRAPH).consume()
            session.run("CALL db.awaitIndexes(120)").consume()
        yield _Client(driver)


def _find(graph, query, types=None, filters=Filters(), near=None):
    found = GraphEngine(graph, timeout=30).search(lucene_terms(query), types, filters, near=near)
    assert not found.partial
    return found


def _ids(found):
    return {(h.type, h.id) for h in found.hits}


@pytest.mark.parametrize("query", ["Δήμος Αθηναίων", "ΔΗΜΟΣ ΑΘΗΝΑΙΩΝ", "δημος αθηναιων",
                                   "municipality athens"])
def test_greek_in_any_spelling_and_by_its_translation(graph, query):
    assert ("authority", "ath") in _ids(_find(graph, query))


def test_a_contract_is_found_by_its_translation(graph):
    found = _find(graph, "limpeza escola", ["contract"])
    assert _ids(found) == {("contract", "k2"), ("contract", "k3")}


def test_filters(graph):
    def keys(**filters):
        return {h.id for h in _find(graph, "limpeza", ["contract"], Filters(**filters)).hits}
    assert keys(nuts="DE2") == {"k2"}
    assert keys(nuts="PT", nuts_country="PRT") == {"k3"}
    assert keys(country="DEU") == {"k2"}
    assert keys(date_from="2020-01-01") == {"k2"}
    assert keys(date_to="2020-01-01") == {"k3"}
    assert keys(sector="90") == {"k2"}


def test_a_country_code_is_not_a_word(graph):
    assert _ids(_find(graph, "aut")) == set()


def test_two_registers_contract_is_one(graph):
    hits = _find(graph, "comboios", ["contract"]).hits
    assert {h.id for h in hits} == {"43688-2026"}
    assert all("contract:43688-2026" in h.members for h in hits)
    assert max(h.meta["value_eur"] or 0 for h in hits) == 746000000.0


def test_a_company_that_is_a_public_body(graph):
    hit = _find(graph, "cp epe", ["company"]).hits[0]
    assert (hit.type, hit.id, hit.title) == ("authority", "cp", "Comboios de Portugal")


def test_an_alias_and_another_script(graph):
    assert ("sanction", "s1") in _ids(_find(graph, "wagner group"))
    assert ("sanction", "s1") in _ids(_find(graph, "вагнера"))


def test_a_wikidata_name(graph):
    assert ("company", "fern") in _ids(_find(graph, "deutsche bahn"))


def test_near_the_reader(graph):
    found = GraphEngine(graph, timeout=30).search(
        lucene_terms("limpeza"), ["contract"], Filters(), keep=1,
        near=Near(level3=frozenset({"PT187"}), country="PRT"))
    assert "k3" in {h.id for h in found.hits}


def test_parliament(graph):
    assert _ids(_find(graph, "animal welfare", ["debate"])) == {("debate", "d1")}
    said = _find(graph, "følende", ["debate"])
    assert _ids(said) == {("debate", "d1")}
    assert said.counts == {"debate": 1}
    for query in ("ajustamento carbonico", "2025/0419(COD)"):
        assert _ids(_find(graph, query, ["procedure"])) == {("procedure", "2025-0419")}
    # By the vote's date: a procedure has none of its own.
    late = Filters(date_from="2026-01-01")
    assert _ids(_find(graph, "carbon border", ["procedure"], late)) == {("procedure", "2025-0419")}
    assert not _ids(_find(graph, "følende", ["debate"], late))


def test_every_kind_answers(graph):
    _find(graph, "νοσοκομείο αθηναίων πανεπιστήμιο ελλάδας δημοκρατία κυβέρνηση υπουργείο ταμείο")
    _find(graph, "one two22 three33 four44 five55 six66 seven77 eight88")


def test_names_are_copied_once(graph):
    acts = KINDS[0]
    read = []

    def titles(_endpoint, keys):
        read.append(keys)
        return {"32016R0679": {"title_pt": ["Regulamento Geral sobre a Proteção de Dados"],
                               "title_en": ["General Data Protection Regulation"]}}
    kind = replace(acts, read=titles)
    for _ in range(2):
        copy_names(graph.driver, "x", kind, 100, pause=0)
    assert read == [["32016R0679"]]
    with graph.session() as session:
        session.run("CALL db.awaitIndexes(60)").consume()
    hit = _find(graph, "proteção de dados", ["legislation"]).hits[0]
    assert hit.titles["pt"] == "Regulamento Geral sobre a Proteção de Dados"


def test_the_copied_names_are_compared_with_the_mirror(graph):
    """After the copy above: agreeing, then with one language changed there."""
    mirror = {"title_pt": ["Regulamento Geral sobre a Proteção de Dados"],
              "title_en": ["General Data Protection Regulation"]}
    kind = replace(KINDS[0], read=lambda _e, keys: {k: mirror for k in keys})
    assert sample_agrees(graph, str, kind, "x") == {"total": 2, "hits": 0, "detail": ""}
    mirror["title_fr"] = ["Règlement général sur la protection des données"]
    found = sample_agrees(graph, str, kind, "x")
    assert (found["total"], found["hits"], found["detail"]) == (3, 1, "32016R0679 title_fr")


def test_the_indexes_are_checked(graph):
    assert search_indexes(graph, str)["violations"] == 0
    with graph.session() as session:
        session.run("DROP INDEX search_petition").consume()
    found = search_indexes(graph, str)
    assert (found["violations"], found["detail"]) == (1, "search_petition is missing")
