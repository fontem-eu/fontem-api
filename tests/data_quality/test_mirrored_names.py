"""What search reads from Virtuoso, by way of the graph, checked against it."""
# pylint: disable=missing-function-docstring,too-few-public-methods
from dataclasses import replace

import pytest

from src.data_quality.assertions.catalog import MIRRORED_NAMES_MAX_DAYS, by_id
from src.data_quality.mirrored_names import differences, sample_agrees, search_indexes
from src.etl.mirror_names import ITEMS, REFRESH_DAYS
from src.search.graph import expected_indexes


class _Client:
    """A graph that answers every query with the same rows."""

    def __init__(self, rows):
        self.rows = rows

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def run(self, _query):
        return self

    def data(self):
        return self.rows


@pytest.mark.parametrize("ours,theirs,wrong", [
    ({"label_de": "Deutsche Bahn"}, {"label_de": ["Deutsche Bahn"]}, []),
    ({"label_de": "Deutsche  Bahn"}, {"label_de": ["Deutsche Bahn"]}, []),
    ({"label_de": "B"}, {"label_de": ["A", "B"]}, []),
    ({"label_de": "Alt"}, {"label_de": ["Neu"]}, ["label_de"]),
    ({}, {"label_mul": ["EUROMALT"]}, ["label_mul"]),
    ({"label_pt": "Retirado"}, {}, ["label_pt"]),
    ({}, {}, []),
])
def test_missing_extra_and_different_names_count(ours, theirs, wrong):
    assert differences(ITEMS, ours, theirs) == wrong


def test_the_sample_is_counted_by_name():
    client = _Client([{"key": "Q1", "names": {"label_de": "Eins", "label_fr": None}},
                      {"key": "Q2", "names": {"label_de": "Zwei"}}])
    mirror = {"Q1": {"label_de": ["Eins"], "label_mul": ["One"]}, "Q2": {"label_de": ["Zwo"]}}
    kind = replace(ITEMS, read=lambda _endpoint, keys: {k: mirror[k] for k in keys})
    assert sample_agrees(client, str, kind, "x") == {
        "total": 3, "hits": 2, "detail": "Q1 label_mul, Q2 label_de"}


def test_a_mirror_that_does_not_answer_is_not_agreement():
    def down(*_):
        raise OSError("down")
    client = _Client([{"key": "Q1", "names": {}}])
    kind = replace(ITEMS, read=down)
    with pytest.raises(OSError):
        sample_agrees(client, str, kind, "x")


def test_no_mirror_configured_is_said(monkeypatch):
    monkeypatch.delenv("VIRTUOSO_SPARQL_URL", raising=False)
    from src.etl.mirror_names import ACTS  # pylint: disable=import-outside-toplevel
    client = _Client([])
    with pytest.raises(RuntimeError):
        sample_agrees(client, str, ACTS)


def test_indexes_missing_broken_or_short_of_a_language():
    rows = [{"name": name, "state": "ONLINE", "properties": sorted(properties)}
            for name, properties in expected_indexes().items()]
    assert search_indexes(_Client(rows), str)["violations"] == 0
    rows[0]["state"] = "FAILED"
    rows[1]["properties"].remove("name_pt")
    found = search_indexes(_Client(rows[:-1]), str)
    assert found["violations"] == 3
    assert "FAILED" in found["detail"]
    assert "lacks name_pt" in found["detail"]


def test_the_share_of_nameless_items_the_loader_missed_would_have_failed():
    evaluate = by_id()["coverage.item_names_present"].evaluate
    assert evaluate({"total": 29769, "covered": 22357})[0] is False
    assert evaluate({"total": 29769, "covered": 29500})[0] is True


def test_staleness_allows_for_the_rereading_period():
    assert MIRRORED_NAMES_MAX_DAYS == REFRESH_DAYS + 30


def test_every_consistency_check_the_catalogue_names_is_wired(monkeypatch):
    from src.data_quality.assertions import __main__ as cli  # pylint: disable=import-outside-toplevel
    monkeypatch.delenv("VIRTUOSO_SPARQL_URL", raising=False)
    run = cli._build_consistency_runner(_Client([]))  # pylint: disable=protected-access
    assert run("SearchIndexes")["violations"] == len(expected_indexes())
    for check in ("CellarMirror", "LegislativeSpine", "CellarFtIndex", "MirroredActTitles"):
        with pytest.raises(RuntimeError, match="not configured"):
            run(check)
    with pytest.raises(ValueError):
        run("NoSuchCheck")
