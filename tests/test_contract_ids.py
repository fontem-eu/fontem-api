"""A contract stored under its OJ S reference is addressed by its
publication number, the form with no slash in it."""
# pylint: disable=protected-access
from unittest.mock import MagicMock

from src.data.contract_ids import oj_s_references, url_id
from src.data.graph.graph_contract_source import GraphContractSource


def test_url_id_turns_a_reference_into_its_publication_number():
    assert url_id("2019/S 200-484950") == "484950-2019"
    assert url_id("2011/S 1-000181") == "000181-2011"
    assert url_id("2016/S 001-000002") == "000002-2016"


def test_url_id_leaves_other_ids_alone():
    assert url_id("484950-2019") == "484950-2019"
    assert url_id("d1579841-93d9-436f-9d8c-199f71f6a660") == "d1579841-93d9-436f-9d8c-199f71f6a660"
    assert url_id("2019/S 200-48495") == "2019/S 200-48495"


def test_references_cover_every_issue_padded_or_not():
    refs = oj_s_references("484950-2019")
    assert "2019/S 1-484950" in refs
    assert "2019/S 001-484950" in refs
    assert "2019/S 200-484950" in refs
    assert "2019/S 255-484950" in refs
    assert all(url_id(r) == "484950-2019" for r in refs)
    assert len(refs) == len(set(refs))


def test_only_a_publication_number_has_references():
    assert not oj_s_references("2019/S 200-484950")
    assert not oj_s_references("d1579841-93d9-436f-9d8c-199f71f6a660")
    assert not oj_s_references("48495-2019")


def _source(*rows):
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    session.run.side_effect = [MagicMock(**{"single.return_value": r}) for r in rows]
    src._neo4j.session.return_value.__enter__ = MagicMock(return_value=session)
    src._neo4j.session.return_value.__exit__ = MagicMock(return_value=False)
    return src, session


ROW = {
    "ct": {"ted_notice_id": "2019/S 200-484950", "title": "Contrat-cadre"},
    "a": {"name": "Buyer", "authority_id": "a1"},
    "c": None,
    "cpv": None,
}


def test_detail_finds_a_contract_stored_only_under_its_reference():
    src, session = _source(None, ROW)
    out = src.get_contract_detail("484950-2019")
    assert out["ted_notice_id"] == "2019/S 200-484950"
    first, second = session.run.call_args_list
    assert first.kwargs["nids"] == ["484950-2019"]
    assert "2019/S 200-484950" in second.kwargs["nids"]


def test_detail_asks_once_when_the_id_resolves():
    src, session = _source(ROW)
    assert src.get_contract_detail("484950-2019") is not None
    assert session.run.call_count == 1


def test_detail_does_not_guess_for_other_ids():
    src, session = _source(None)
    assert src.get_contract_detail("no-such-notice") is None
    assert session.run.call_count == 1
