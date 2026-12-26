"""The graph engine's queries and what it makes of the rows."""
# pylint: disable=missing-function-docstring,too-few-public-methods
from neo4j.exceptions import ClientError

from src.search import graph
from src.search.graph import BY_TYPE, GraphEngine, candidates_query, index_statements, lucene
from src.search.model import Filters
from src.search.scoring import Near
from src.search.text import lucene_terms


class _Result(list):
    def data(self):
        return list(self)

    def single(self):
        return self[0]


class _Neo4j:
    """Answers each query with ``answer(text, params)``; those about Wikidata
    items, which run beside every search for a company, with ``items``."""

    def __init__(self, answer, items=()):
        self._answer, self._items, self.log = answer, items, []

    def session(self, **_):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def run(self, statement, **params):
        if "search_wikidata" in statement.text:
            return _Result(self._items)
        self.log.append((statement.text, params))
        return _Result(self._answer(statement.text, params))


def _company(key, name, **more):
    return {"id": key, "importance": 1.0, "country": "DEU", "nuts": None, "date": None,
            "node": {"name": name}, "members": [], **more}


def test_every_kind_has_an_index_over_what_it_is_searched_by():
    statements = [s for s in index_statements() if s.startswith("CREATE")]
    assert len(statements) == len(graph.KINDS)
    assert not set(graph.RETIRED_INDEXES) & set(graph.expected_indexes())
    contract = next(s for s in statements if "search_contract" in s)
    assert "n.title_pt" in contract
    assert "n.nuts" in contract
    assert "standard-folding" in contract


def test_filters_are_part_of_the_lookup():
    asked = lucene(BY_TYPE["contract"], lucene_terms("hospital"),
                   Filters(nuts="PT17", date_from="2024-03-01", date_to="2025-01-31"), every=True)
    assert asked == ("+(+(hospital^4 hospit*)) +nuts:pt17* +publication_date:(2024 2025)")


def test_a_country_takes_what_is_coded_with_the_country_alone():
    asked = lucene(BY_TYPE["contract"], lucene_terms("hospital"),
                   Filters(nuts="PT", nuts_country="PRT"), every=True)
    assert asked.endswith("+(nuts:pt* country:prt)")


def test_a_word_that_reads_like_a_code_is_asked_of_the_names_only():
    asked = lucene(BY_TYPE["authority"], lucene_terms("prt"), Filters(), every=True)
    assert "name:prt^4" in asked
    assert "name_pt:prt^4" in asked
    assert "country" not in asked


def test_a_companys_region_is_checked_after_the_index():
    assert "STARTS WITH $nuts" in candidates_query(BY_TYPE["company"], Filters(nuts="PT17"))
    assert "STARTS WITH $nuts" not in candidates_query(BY_TYPE["contract"], Filters(nuts="PT17"))


def test_any_word_will_do_when_hardly_anything_has_them_all():
    def answer(_text, params):
        return [_company("all", "School cleaning contracts Ltd")] if params["ft"].startswith("+") \
            else [_company("some", "School cleaning Ltd")]
    neo4j = _Neo4j(answer)
    found = GraphEngine(neo4j).search(lucene_terms("school cleaning contracts"), ["company"],
                                      Filters())
    assert {h.id for h in found.hits} == {"all", "some"}
    # What has every word is what is counted.
    assert found.counts == {"company": 1}
    assert len(neo4j.log) == 2


def test_a_full_page_is_counted_and_the_readers_country_asked_too():
    def answer(text, _params):
        if "count(*)" in text:
            return [{"n": 4321}]
        if "$near3" in text:
            return [_company("local", "Banco", country="PRT")]
        return [_company(str(i), "Bank") for i in range(3)]
    neo4j = _Neo4j(answer)
    found = GraphEngine(neo4j).search(lucene_terms("bank"), ["company"], Filters(), keep=3,
                                      near=Near(country="PRT"))
    assert found.counts == {"company": 4321}
    assert {h.id for h in found.hits} == {"0", "1", "2", "local"}
    assert "+country:prt" in neo4j.log[-1][1]["ft"]


def test_one_kind_failing_is_named_and_the_others_answer():
    def answer(text, _params):
        if "search_person" in text:
            raise ClientError("no such index")
        return [_company("a", "Acme")]
    found = GraphEngine(_Neo4j(answer)).search(lucene_terms("acme"), ["company", "person"],
                                               Filters())
    assert [h.id for h in found.hits] == ["a"]
    assert found.partial == ["person"]


def test_a_company_joined_to_a_public_body_is_the_public_body():
    members = [
        {"type": "company", "id": "c", "name": "CP EPE", "aliases": None, "nuts": None,
         "links": [3, 0]},
        {"type": "authority", "id": "a", "name": "Comboios de Portugal", "aliases": None,
         "nuts": "PT170", "links": [0, 900]},
    ]
    row = _company("c", "CP EPE", members=members)
    found = GraphEngine(_Neo4j(lambda *_: [row])).search(lucene_terms("cp"), ["company"], Filters())
    hit = found.hits[0]
    assert (hit.type, hit.id, hit.title, hit.nuts) == (
        "authority", "a", "Comboios de Portugal", "PT170")
    assert hit.members == {"company:c", "authority:a"}
    assert hit.other_names == ["CP EPE"]


def test_a_contract_two_registers_publish_is_teds():
    row = {"id": "base-pt:1", "importance": 0.0, "country": "PRT", "nuts": None,
           "date": "2026-01-02", "node": {"title": "Comboios", "cpv": "34620000"},
           "value_eur": 5e6, "twin": "43688-2026", "buyer": "cp"}
    found = GraphEngine(_Neo4j(lambda *_: [row])).search(lucene_terms("comboios"), ["contract"],
                                                         Filters())
    hit = found.hits[0]
    assert hit.id == "43688-2026"
    assert {"contract:base-pt:1", "contract:43688-2026", "again:cp:comboios"} <= hit.members
    assert hit.meta["value_eur"] == 5e6


def test_a_greek_word_is_asked_of_greek_and_original_fields():
    asked = lucene(BY_TYPE["petition"], lucene_terms("ΔΗΜΟΣ ΑΘΗΝΑΙΩΝ"), Filters(), every=True)
    assert "title_el:" in asked
    assert "title:" in asked
    assert "title_de:" not in asked


def test_no_query_passes_lucenes_clause_limit():
    longest = "νοσοκομείο αθηναίων πανεπιστήμιο ελλάδας δημοκρατία κυβέρνηση υπουργείο οικονομικών"
    for query in (longest, "one22 two22 three22 four22 five22 six22 seven22 eight22 nine22"):
        for kind in graph.KINDS:
            asked = lucene(kind, lucene_terms(query), Filters(), every=True)
            fields = 1 if ":" in asked else len(kind.texts) + 3
            assert (asked.count("^4") + asked.count("*")) * fields <= 1024, kind.type


def test_a_wikidata_name_finds_the_entity_it_describes():
    row = {"id": "Q9322", "importance": 2.0, "country": None, "nuts": None, "date": None,
           "node": {"label_en": "Deutsche Bahn", "label_bg": "Дойче Бан"},
           "linked": [{"type": "company", "id": "fern", "name": "DB Fernverkehr AG",
                       "country": "DEU", "nuts": None, "links": [5, 0]}]}
    found = GraphEngine(_Neo4j(lambda *_: [], items=[row])).search(
        lucene_terms("Дойче Бан"), ["company"], Filters())
    assert [(h.type, h.id, h.title) for h in found.hits] == [
        ("company", "fern", "DB Fernverkehr AG")]
    assert "wikidata" not in found.counts


def _debate(key, title, **more):
    return {"id": key, "importance": 3.0, "country": None, "nuts": None, "date": "2023-03-16",
            "node": {"title_en": title, "report_id": "CRE-9-2023-03-16-ITM-012", "speeches": 40},
            **more}


def test_a_debate_is_shown_without_its_number_on_the_agenda():
    row = _debate("d1", "12. Long term commitment to animal welfare (debate)")
    row["node"]["title_pt"] = "12. Compromisso de longo prazo com o bem-estar dos animais (debate)"
    found = GraphEngine(_Neo4j(lambda text, _: [row] if "search_debate" in text else [])).search(
        lucene_terms("animal welfare"), ["debate"], Filters())
    hit = found.hits[0]
    assert hit.title == "Long term commitment to animal welfare"
    assert hit.titles["pt"] == "Compromisso de longo prazo com o bem-estar dos animais"


def test_a_speech_leads_to_its_debate_and_says_who_spoke():
    speech = {"text": "Dyr er følende væsener", "text_en": "Animals are sentient beings",
              "speaker_name": "Niels Fuglsang"}

    def answer(text, _params):
        if "search_speech" in text:
            return [_debate("d1", "12. Animal welfare (debate)", found=[speech])]
        return []
    found = GraphEngine(_Neo4j(answer)).search(lucene_terms("følende væsener"), ["debate"],
                                               Filters())
    assert [(h.type, h.id) for h in found.hits] == [("debate", "d1")]
    assert found.hits[0].said_by["Dyr er følende væsener"] == "Niels Fuglsang"
    assert found.counts == {"debate": 1}


def test_votes_lead_to_the_procedure_they_were_on():
    vote = {"title_en": "Carbon Border Adjustment Mechanism: extension of its scope"}
    row = {"id": "2025-0419", "importance": 4.0, "country": None, "nuts": None, "date": None,
           "node": {"title_en": "Amending Regulation (EU) 2023/956", "label": "2025/0419(COD)",
                    "votes": 31}, "found": [vote]}
    found = GraphEngine(_Neo4j(lambda text, _: [row] if "search_vote" in text else [])).search(
        lucene_terms("carbon border adjustment mechanism"), None, Filters())
    hit = found.hits[0]
    assert (hit.type, hit.id, hit.context) == ("procedure", "2025-0419", "2025/0419(COD)")
    assert hit.meta == {"label": "2025/0419(COD)", "votes": 31}
    assert found.counts == {"procedure": 1}


def test_speeches_and_votes_are_not_results_of_their_own():
    for kind in ("speech", "vote"):
        assert BY_TYPE[kind].leads
        assert BY_TYPE[kind].to in BY_TYPE
    asked = candidates_query(BY_TYPE["speech"], Filters())
    assert "RETURN n.debate_id AS id" in asked
    assert "AS found" in asked


def test_a_lobbying_entry_stands_for_the_records_it_is_filed_under_too():
    """Its record is joined to the company it is (the consolidator's lobbying lane), so the
    entry groups with the company's hit (service.merge) instead of beside it."""
    assert "FILED_BY" in candidates_query(BY_TYPE["eu_lobbying"], Filters())
    row = {"id": "763743132433-49", "importance": 1.0, "country": "USA", "nuts": None,
           "date": None, "node": {"detail_name": "Jane Street Group", "filed_by": ["rec"]}}
    found = GraphEngine(_Neo4j(lambda *_: [row])).search(lucene_terms("jane street"),
                                                         ["eu_lobbying"], Filters())
    assert found.hits[0].members == {"eu_lobbying:763743132433-49", "company:rec"}
