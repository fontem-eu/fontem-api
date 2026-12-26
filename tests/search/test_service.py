"""Merging the stores' hits into one list."""
# pylint: disable=redefined-outer-name
import time

import pytest

from src.search import service
from src.search.datasets import DatasetsEngine
from src.search.model import Filters, Found, Hit
from src.search.scoring import NEAR_BOOST, Near, score
from src.search.service import Asked, SearchService, merge, snippet
from src.search.text import Text


@pytest.fixture(autouse=True)
def _no_cache():
    service._CACHE.clear()  # pylint: disable=protected-access


def _hit(kind, key, title, *, members=(), texts=(), **more):
    return Hit(type=kind, id=key, title=title, texts=[Text(title), *texts],
               members=frozenset({f"{kind}:{key}", *members}), **more)


class _Engine:
    """An engine that answers what it is given, after a while if told to."""

    def __init__(self, found=None, wait=0.0):
        self.found, self.wait, self.calls = found or Found(), wait, 0

    def search(self, *_args, **_kwargs):
        """The canned answer."""
        self.calls += 1
        time.sleep(self.wait)
        return Found(hits=list(self.found.hits), counts=dict(self.found.counts),
                     partial=list(self.found.partial))


def _service(graph=None, datasets=None):
    return SearchService(_Engine(graph), _Engine(datasets))


def test_a_data_set_and_a_company_are_in_one_order():
    crime = _hit("dataset", "crim", "Police-recorded offences", importance=8.0,
                 texts=[Text("Violações", 0.75)])
    firm = _hit("company", "c1", "Violac Lda")
    answer = _service(Found(hits=[firm]), datasets=Found(hits=[crime])).search(
        Asked(query="violações"))
    assert [r["id"] for r in answer.results] == ["crim", "c1"]
    assert answer.results[0]["matched"] == "Violações"


def test_records_of_one_entity_are_one_result():
    one = score("acme", _hit("company", "a", "Acme", members={"company:b"}))
    two = score("acme", _hit("company", "b", "Acme Holding", members={"company:a"}))
    other = score("acme", _hit("company", "z", "Acme Italia"))
    assert [s.hit.id for s in merge([two, one, other])] == ["a", "z"]


def test_hits_joined_only_through_a_third_are_one_result():
    ends = [score("acme", _hit("company", k, "Acme", members={f"company:{m}"}))
            for k, m in (("a", "x"), ("b", "y"))]
    bridge = score("acme", _hit("company", "c", "Acme", members={"company:x", "company:y"}))
    assert len(merge([*ends, bridge])) == 1


def test_a_public_body_stands_for_a_group_that_has_one():
    firm = score("lisboa", _hit("company", "c", "Lisboa", importance=9, members={"authority:a"}))
    body = score("lisboa", _hit("authority", "a", "Município de Lisboa"))
    merged = merge([firm, body])
    assert [(s.hit.type, s.score) for s in merged] == [("authority", firm.score)]


def test_a_lobbying_entry_and_the_company_it_is_filed_under_are_one_result_on_its_card():
    """Companies showed as companies and again as lobbyists (owner, 2026-12-26)."""
    entry = score("jane street", _hit("eu_lobbying", "763743132433-49", "Jane Street Group",
                                      importance=9, members={"company:rec"}))
    firm = score("jane street", _hit("company", "jsg", "JANE STREET GROUP, LLC",
                                     members={"company:rec"}))
    merged = merge([entry, firm])
    assert [(s.hit.type, s.hit.id) for s in merged] == [("company", "jsg")]
    assert merged[0].score == max(entry.score, firm.score)


def test_an_entry_nobody_filed_stays_a_result_of_its_own():
    entry = score("jane doe", _hit("eu_lobbying", "111-22", "Jane Doe"))
    assert [s.hit.type for s in merge([entry])] == ["eu_lobbying"]


def test_the_reader_sees_their_language_and_the_original():
    act = _hit("legislation", "32016R0679", "General Data Protection Regulation",
               titles={"pt": "Regulamento Geral sobre a Proteção de Dados"},
               texts=[Text("Regulamento Geral sobre a Proteção de Dados", 0.97)])
    card = _service(Found(hits=[act])).search(
        Asked(query="proteção de dados", lang="pt")).results[0]
    assert card["title"] == "Regulamento Geral sobre a Proteção de Dados"
    assert card["title_original"] == "General Data Protection Regulation"
    assert "matched" not in card


def test_a_late_engine_is_named_and_holds_nobody_up(monkeypatch):
    monkeypatch.setattr(service, "DEADLINE_S", 0.1)
    late = _Engine(wait=0.5)
    stores = SearchService(_Engine(Found(hits=[_hit("company", "a", "Acme")])), late)
    started = time.perf_counter()
    answer = stores.search(Asked(query="acme"))
    assert time.perf_counter() - started < 0.4
    assert [r["id"] for r in answer.results] == ["a"]
    assert answer.partial == ["datasets"]


def test_only_a_whole_answer_is_kept():
    whole = _Engine(Found(hits=[_hit("company", "a", "Acme")]))
    stores = SearchService(whole, _Engine())
    for offset in (0, 20):
        stores.search(Asked(query="acme", offset=offset))
    assert whole.calls == 1
    part = _Engine(Found(partial=["contract"]))
    stores = SearchService(part, _Engine())
    for _ in range(2):
        stores.search(Asked(query="other"))
    assert part.calls == 2


def test_the_readers_region_lifts_what_is_in_it():
    near = Near(level3=frozenset({"PT170"}), level2=frozenset({"PT17"}), country="PRT")
    local = _hit("authority", "l", "Hospital de Lisboa", nuts="PT170", country="PRT")
    far = _hit("authority", "f", "Hospital de Madrid", nuts="ES300", country="ESP")
    assert score("hospital", local, near).score == pytest.approx(
        (1 + NEAR_BOOST["level3"]) * score("hospital", far, near).score, rel=0.01)


def test_a_data_set_is_found_by_what_it_counts():
    row = {"code": "crim_off_cat", "label": "Recorded offences", "theme": "crime",
           "dim_labels": {"geo": {"AT": "Austria"}, "iccs": {"ICCS03011": "Rape"}}}
    stores = SearchService(_Engine(), DatasetsEngine(lambda: [row]))
    assert stores.search(Asked(query="rape")).results[0]["id"] == "crim_off_cat"
    assert not stores.search(Asked(query="austria")).results


def test_a_filter_leaves_data_sets_out():
    engine = DatasetsEngine(lambda: [{"code": "x", "label": "Population"}])
    assert engine.search(None, Filters(nuts="PT")).hits == []
    assert engine.search(["company"], Filters()).hits == []


def test_a_snippet_shows_where_the_word_is():
    text = "Lorem ipsum dolor sit amet " * 20 + "climate action now " + "consectetur elit " * 20
    quoted = snippet("climate", text)
    assert "climate action" in quoted
    assert len(quoted) < 170


def test_counts_are_the_stores_whatever_is_listed():
    listed = [_hit("company", str(i), "Banco") for i in range(3)]
    crime = _hit("dataset", "crim", "Banco de dados")
    answer = _service(Found(hits=listed, counts={"company": 2, "contract": 40}),
                      datasets=Found(hits=[crime])).search(Asked(query="banco"))
    assert answer.counts == {"company": 2, "contract": 40, "dataset": 1}


def test_a_match_the_reader_cannot_see_is_shown():
    act = _hit("legislation", "31992R1587", "Regulation on the supply of refined rape seed oil",
               titles={"pt": "Regulamento relativo ao fornecimento de óleo de colza"})
    stores = _service(Found(hits=[act]))
    assert "rape seed" in stores.search(Asked(query="rape", lang="pt")).results[0]["matched"]
    assert "matched" not in stores.search(Asked(query="rape", lang="en")).results[0]


def test_what_a_speaker_said_is_quoted_with_their_name():
    words = "Animals are sentient beings"
    debate = _hit("debate", "d1", "Long term commitment", texts=[Text(words, 0.5)],
                  said_by={words: "Niels Fuglsang"})
    card = _service(Found(hits=[debate])).search(Asked(query="sentient")).results[0]
    assert card["matched"] == f"Niels Fuglsang: {words}"


def test_the_first_pages_are_cut_out_of_one_list():
    depths = [service._depth(Asked(query="x", offset=o)) for o in (0, 20, 40, 60, 2_000)]  # pylint: disable=protected-access
    assert depths[0] == depths[1] == depths[2] < depths[3]
    assert depths[4] == service.MAX_KEEP
