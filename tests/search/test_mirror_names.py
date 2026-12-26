"""Names copied from Virtuoso onto the nodes they name."""
# pylint: disable=missing-function-docstring,too-few-public-methods
import httpx
import pytest

from src.etl import mirror_names
from src.etl.mirror_names import (ACTS, ITEMS, KINDS, Names, act_titles, copy_names, item_labels,
                                   stored)


class _Run:
    def __init__(self, rows):
        self._rows = rows

    def data(self):
        return self._rows

    def consume(self):
        return None


class _Driver:
    """Holds keys still to read, and what was written."""

    def __init__(self, keys):
        self.keys, self.written = keys, {}

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def run(self, text, **params):
        if "UNWIND" in text:
            self.written.update({r["key"]: r["names"] for r in params["rows"]})
            return _Run([])
        left = [k for k in self.keys if k > params["after"] and k not in self.written]
        return _Run([{"key": k} for k in left[:params["batch"]]])


def test_an_acts_titles_by_language(monkeypatch):
    lang = "http://publications.europa.eu/resource/authority/language/"
    monkeypatch.setattr(mirror_names, "sparql", lambda *_: [
        {"celex": "32016R0679", "lang": lang + "POR", "title": "Proteção\n de dados"},
        {"celex": "32016R0679", "lang": lang + "ELL", "title": "Προστασία δεδομένων"},
        {"celex": "32016R0679", "lang": lang + "NOR", "title": "Personvern"}])
    assert act_titles("x", ["32016R0679"]) == {"32016R0679": {
        "title_pt": ["Proteção de dados"], "title_el": ["Προστασία δεδομένων"]}}


def test_the_live_graphs_label_wins(monkeypatch):
    def row(graph, label):
        return {"item": {"value": mirror_names.wm.WD + "Q9322"}, "g": {"value": graph},
                "label": {"value": label, "xml:lang": "de"}}
    rows = [row(mirror_names.wm.LIVE_GRAPH, "Deutsche Bahn"),
            row(mirror_names.wm.BULK_GRAPH, "Bahn (alt)")]
    for order in (rows, rows[::-1]):
        reply = httpx.Response(200, json={"results": {"bindings": order}},
                               request=httpx.Request("POST", "http://x"))
        monkeypatch.setattr(httpx, "post", lambda *a, reply=reply, **k: reply)
        assert item_labels("http://x", ["Q9322"]) == {"Q9322": {"label_de": ["Deutsche Bahn"]}}


def test_a_name_that_is_the_same_in_every_language_is_asked_for(monkeypatch):
    asked = []

    def post(_url, data, **_):
        asked.append(data["query"])
        return httpx.Response(200, json={"results": {"bindings": []}},
                              request=httpx.Request("POST", "http://x"))
    monkeypatch.setattr(httpx, "post", post)
    item_labels("http://x", ["Q131889800"])
    assert '"mul"' in asked[0]
    assert '"pt"' in asked[0]
    assert "label_mul" in ITEMS.properties


def test_an_act_with_two_titles_in_a_language_stores_the_same_one_every_time(monkeypatch):
    lang = "http://publications.europa.eu/resource/authority/language/ENG"
    rows = [{"celex": "1", "lang": lang, "title": t} for t in ("B title", "A title")]
    for order in (rows, rows[::-1]):
        monkeypatch.setattr(mirror_names, "sparql", lambda *_, order=order: order)
        names = act_titles("x", ["1"])["1"]
        assert names == {"title_en": ["A title", "B title"]}
        assert stored(ACTS, names)["title_en"] == "A title"


def _kind(read):
    return Names("acts", "LegalAct", "celex", ("title_pt", "title_en"), read)


def test_every_node_asked_about_is_marked_read():
    driver = _Driver(["1", "2", "3"])
    kind = _kind(lambda _e, keys: {"1": {"title_pt": ["Um"]}})
    assert copy_names(driver, "x", kind, 100, pause=0) == {"read": 3, "named": 1, "failed": 0}
    # A language the mirror has no more is cleared; a node it has nothing for
    # is left as it was.
    assert driver.written == {"1": {"title_pt": "Um", "title_en": None}, "2": {}, "3": {}}


def test_a_failed_batch_is_left_for_the_next_run(monkeypatch):
    monkeypatch.setattr(mirror_names, "BATCH", 1)

    def read(_endpoint, keys):
        if keys == ["1"]:
            raise httpx.ReadTimeout("slow")
        return {}
    driver = _Driver(["1", "2"])
    counts = copy_names(driver, "x", _kind(read), 100, pause=0)
    assert counts == {"read": 1, "named": 0, "failed": 1}
    assert "1" not in driver.written


def test_a_mirror_that_is_down_ends_the_run(monkeypatch):
    monkeypatch.setattr(mirror_names, "BATCH", 1)

    def read(*_):
        raise httpx.ConnectError("down")
    driver = _Driver(list("123456789"))
    kind = _kind(read)
    with pytest.raises(httpx.ConnectError):
        copy_names(driver, "x", kind, 100, pause=0)


def test_the_two_kinds():
    assert [(k.label, k.key) for k in KINDS] == [("LegalAct", "celex"), ("WikidataItem", "qid")]
