"""Legal acts and Wikidata items in search (src/etl/search_graph_index.py).

Rows built from the graph and the mirror; pages written incrementally (only
what changed is embedded again); rows of nodes that are gone deleted, but
never after an incomplete pass. The writing tests run against a real
Postgres with pgvector, like test_search_lex_pg.py (SEARCH_PG_TEST_DSN).
"""
# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access
from __future__ import annotations

import os

import psycopg
import pytest

from src.api.routers.search import _shape_indexed_from_graph
from src.data.sparql import wikidata_mirror as wm
from src.etl import search_graph_index as sgi

# ── Rows ──────────────────────────────────────────────────────────────


def test_an_act_is_found_by_its_title_and_links_out_to_eur_lex():
    row = sgi.act_row({"celex": "32016R0679", "title_en": "General Data Protection Regulation",
                       "title_fr": "Règlement général sur la protection des données",
                       "doc_type": "Regulation", "date": "2016-04-27", "in_force": "true",
                       "eli": "http://data.europa.eu/eli/reg/2016/679/oj"})
    assert row.entity_type == "legislation" and row.entity_id == "32016R0679"
    assert row.name == "General Data Protection Regulation"
    assert row.other_names == "Règlement général sur la protection des données"
    assert row.embed_text.startswith("General Data Protection Regulation — Regulation, 2016-04-27")
    assert row.meta["eurlex_url"].endswith("?uri=CELEX:32016R0679") and row.meta["in_force"]


def test_an_act_with_only_a_french_title_is_found_by_it_and_one_with_none_is_left_out():
    row = sgi.act_row({"celex": "x", "title_fr": "Décision du Conseil", "doc_type": "Decision"})
    assert row.name == "Décision du Conseil" and row.other_names == ""
    assert sgi.act_row({"celex": "y", "doc_type": "Decision"}) is None


def test_an_item_is_found_by_every_label_and_names_what_it_describes():
    linked = [{"type": "company", "id": "c1", "name": "DB Fernverkehr AG", "country": "DEU"},
              {"type": None, "id": "x"}]
    row = sgi.item_row("Q9322", linked, {
        "labels": {"de": "Deutsche Bahn", "en": "Deutsche Bahn", "fr": "Deutsche Bahn AG"},
        "description": "German railway company"})
    assert (row.name, row.other_names) == ("Deutsche Bahn", "Deutsche Bahn AG")
    assert row.embed_text == "Deutsche Bahn — German railway company"
    assert row.country == "DEU"
    assert row.meta["links"] == [linked[0]]
    assert sgi.item_row("Q1", [], {"labels": {}}) is None
    # No English label: any language will do.
    assert sgi.item_row("Q2", [], {"labels": {"pt": "Lisboa"}}).name == "Lisboa"


def test_mirror_labels_reads_languages_and_the_english_description():
    class Mirror:
        def __init__(self):
            self.queries = []

        def _select(self, query):
            self.queries.append(query)
            item = {"value": f"{wm.WD}Q9322"}
            return [{"item": item, "label": {"value": "Deutsche Bahn", "xml:lang": "de"}},
                    {"item": item, "label": {"value": "Deutsche Bahn AG", "xml:lang": "fr"}},
                    {"item": item, "description": {"value": "German railway company",
                                                   "xml:lang": "en"}}]

    mirror = Mirror()
    found = sgi.mirror_labels(mirror, ["Q9322", "Q1"])
    assert found["Q9322"] == {"labels": {"de": "Deutsche Bahn", "fr": "Deutsche Bahn AG"},
                              "description": "German railway company"}
    assert found["Q1"] == {"labels": {}, "description": None}
    query = mirror.queries[0]
    assert f"<{wm.LIVE_GRAPH}>" in query and f"<{wm.BULK_GRAPH}>" in query
    assert '"en"' in query and '"pt"' in query and f"<{wm.WD}Q1>" in query


def test_a_politician_is_found_by_name_and_carries_their_affiliation():
    row = sgi.politician_row({"person_id": "22858", "name": "Fabienne Keller", "country": "FRA",
                          "group": "Renew", "party_name": "Renaissance", "is_member": True,
                          "in_office": False, "role": None})
    assert (row.entity_type, row.entity_id, row.name) == ("politician", "22858", "Fabienne Keller")
    assert row.embed_text == "Fabienne Keller — Renaissance · Renew"
    assert row.meta == {"group": "Renew", "party_name": "Renaissance", "is_member": True,
                        "in_office": False}
    assert sgi.politician_row({"person_id": "229629", "name": None}) is None
    card = [{"type": "politician", "title": row.name, "subtitle": "Renaissance · Renew",
             "context": "", "meta": row.meta}]
    _shape_indexed_from_graph(card, "pt")
    assert card[0]["subtitle"] == "" and card[0]["meta"]["group"] == "Renew"


def test_result_cards_for_acts_and_items():
    results = [
        {"type": "legislation", "title": "General Data Protection Regulation", "date": "2016-04-27",
         "meta": {"doc_type": "Regulation", "celex": "32016R0679",
                  "title_en": "General Data Protection Regulation",
                  "title_fr": "Règlement général sur la protection des données"}},
        {"type": "wikidata", "title": "Deutsche Bahn", "context": "",
         "meta": {"links": [{"type": "company", "id": "c1", "name": "DB Fernverkehr AG"}]}},
    ]
    _shape_indexed_from_graph(results, "fr")
    act, item = results
    assert act["title"] == "Règlement général sur la protection des données"
    assert act["title_original"] == "General Data Protection Regulation"
    assert (act["subtitle"], act["context"]) == ("Regulation, 2016-04-27", "CELEX 32016R0679")
    assert item["context"] == "DB Fernverkehr AG"


# ── Writing (real Postgres) ──────────────────────────────────────────

DSN = os.environ.get("SEARCH_PG_TEST_DSN")
pg = pytest.mark.skipif(not DSN, reason="SEARCH_PG_TEST_DSN not set")


@pytest.fixture
def conn():
    from tests.test_search_lex_pg import _SINK_DDL  # pylint: disable=import-outside-toplevel
    with psycopg.connect(DSN, autocommit=True) as setup:
        setup.execute(_SINK_DDL.replace("vector(3)", "vector(2)"))
    with psycopg.connect(DSN) as connection:
        yield connection


class Embedder:
    def __init__(self):
        self.calls = []

    def __call__(self, texts):
        self.calls.append(list(texts))
        return [([0.5, 0.5], "test@1") for _ in texts]


def _act(celex, title):
    return {"celex": celex, "title_en": title, "doc_type": "Regulation", "date": "2020-01-01",
            "in_force": "true"}


class _Driver:
    """A graph of legal acts, paged like Neo4j would page them."""

    def __init__(self, acts):
        self.acts = sorted(acts, key=lambda a: a["celex"])

    def session(self, **_):
        driver = self

        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return None

            def run(self, _query, after, page):
                rows = [a for a in driver.acts if a["celex"] > after][:page]
                return [type("R", (), {"data": lambda self, r=r: r})() for r in rows]
        return _Session()


@pg
def test_a_pass_embeds_new_acts_once_and_deletes_the_gone(conn):
    embed = Embedder()
    driver = _Driver([_act("a", "Act one"), _act("b", "Act two"), _act("c", "Act three")])
    first = sgi.legislation_pass(driver, conn, embed, page=2)
    assert (first.seen, first.embedded, first.deleted) == (3, 3, 0)
    # Nothing changed: nothing is embedded again.
    again = sgi.legislation_pass(driver, conn, embed, page=2)
    assert (again.embedded, again.updated) == (0, 0)
    # One retitled, one repealed (gone from the graph), one only re-dated.
    driver.acts = [_act("a", "Act one, amended"), {**_act("c", "Act three"), "in_force": "false"}]
    third = sgi.legislation_pass(driver, conn, embed, page=2)
    assert (third.embedded, third.updated, third.deleted) == (1, 1, 1)
    rows = dict(conn.execute("SELECT entity_id, embed_text FROM search.entity_embeddings"
                             " WHERE entity_type = 'legislation'").fetchall())
    assert set(rows) == {"a", "c"} and rows["a"].startswith("Act one, amended")
    assert conn.execute("SELECT meta->>'in_force' FROM search.entity_embeddings"
                        " WHERE entity_id = 'c'").fetchone()[0] == "false"


@pg
def test_an_incomplete_wikidata_pass_deletes_nothing(conn, monkeypatch):
    embed = Embedder()
    sgi.write(conn, [sgi.Row("wikidata", "Q1", "Kept", "Kept")], embed, sgi.Counts())

    class Down:
        def _select(self, _query):
            raise wm.MirrorUnavailable("down")

    class Items:
        def session(self, **_):
            class _S:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return None

                def run(self, _q, after, page):  # pylint: disable=unused-argument
                    rows = [{"qid": "Q2", "linked": []}] if after == "" else []
                    return [type("R", (), {"data": lambda self, r=r: r})() for r in rows]
            return _S()

    monkeypatch.setattr(sgi, "MIRROR_GIVE_UP", 1)
    with pytest.raises(wm.MirrorUnavailable):
        sgi.wikidata_pass(Items(), conn, embed, Down(), pause=0)
    assert conn.execute("SELECT count(*) FROM search.entity_embeddings").fetchone()[0] == 1
