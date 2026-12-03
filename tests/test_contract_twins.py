"""A contract published in TED and in BASE: both shown, and where they disagree."""

from src.data.graph.contract_twins import (conflicts, register_block, same_company,
                                           twins_block)


def _w(name, gmr_id=None, vat=None, same_as=()):
    return {"name": name, "gmr_id": gmr_id, "vat": vat, "same_as": list(same_as)}


TED = {"ted_notice_id": "069439-2024", "contract_key": "proc-1", "value_eur": 1000.0,
       "procedure_type": "open", "tenders_received": 3, "publication_date": "2024-03-01",
       "winners": [_w("MEO - Serviços de Comunicações e Multimédia, S.A.", "g-ted")]}
BASE = {"contract_key": "base-pt:1", "source": "base-pt", "value_eur": 1000.0,
        "procedure_type": "open", "tenders_received": 3, "signed_date": "2024-02-10",
        "winners": [_w("Meo, SA", "g-base")]}


def _lot(**over):
    return {**BASE, **over}


def test_a_pair_that_agrees_has_no_conflicts():
    block = twins_block([TED, BASE])
    assert block["conflicts"] == []
    assert block["ted"]["ted_notice_id"] == "069439-2024"
    assert block["base"][0]["contract_key"] == "base-pt:1"
    assert block["base"][0]["date"] == "2024-02-10" and block["ted"]["date"] == "2024-03-01"


def test_no_twin_no_block():
    assert twins_block([]) is None and twins_block(None) is None and twins_block([TED]) is None


def test_the_lots_are_summed_against_the_procedure():
    assert not conflicts(TED, [_lot(value_eur=400.0), _lot(value_eur=600.0)])
    out = conflicts(TED, [_lot(value_eur=400.0), _lot(value_eur=1600.0)])
    assert len(out) == 1
    assert out[0] == {"field": "value_eur", "ted": 1000.0, "base": 2000.0, "difference_pct": 100.0}


def test_rounding_is_not_a_disagreement():
    assert not conflicts(TED, [_lot(value_eur=1009.0)])
    assert not conflicts({**TED, "value_eur": 50.0}, [_lot(value_eur=50.9)])


def test_a_scale_error_is_flagged():
    out = conflicts({**TED, "value_eur": 1_000_000.0}, [_lot(value_eur=1000.0)])
    assert [(c["field"], c["difference_pct"]) for c in out] == [("value_eur", -99.9)]


def test_one_company_under_two_records_is_one_winner():
    assert same_company(_w("A", "g1"), _w("B", "g1"))
    assert same_company(_w("A", "g1", same_as=["g2"]), _w("B", "g2"))  # SAME_AS, either way
    assert same_company(_w("A", "g1"), _w("B", "g2", same_as=["g1"]))
    assert same_company(_w("A", vat="PT 508 306 000"), _w("B", vat="PT508306000"))
    assert same_company(_w("Caixa Económica Montepio Geral"),
                        _w("CAIXA ECONÓMICA MONTEPIO GERAL, Caixa Económica Bancária, S.A."))
    assert not same_company(_w("Construções Silva, Lda"), _w("Construções Costa, Lda"))
    assert not same_company(_w("SA"), _w("Lda"))  # nothing but legal forms
    assert not same_company(_w("A2 Lda"), _w("A2 Comércio Lda"))  # too short to say


def test_a_winner_only_one_side_names_is_flagged():
    out = conflicts(TED, [_lot(winners=[_w("Meo, SA"), _w("BMWT - Consultoria, Lda")])])
    assert len(out) == 1
    assert out[0] == {"field": "winners",
                 "ted": ["MEO - Serviços de Comunicações e Multimédia, S.A."],
                 "base": ["BMWT - Consultoria, Lda", "Meo, SA"]}


def test_procedure_and_tenders_disagreements():
    out = conflicts({**TED, "procedure_type": "restricted", "tenders_received": 1},
                    [_lot(procedure_type="neg-w-call", tenders_received=8)])
    assert {c["field"]: (c["ted"], c["base"]) for c in out} == {
        "procedure_type": ("restricted", ["neg-w-call"]), "tenders_received": (1, 8)}


def test_ted_catch_all_procedures_and_multi_lot_tenders_are_not_compared():
    assert not conflicts({**TED, "procedure_type": "oth-single"},
                     [_lot(procedure_type="neg-wo-call")])
    assert not conflicts({**TED, "tenders_received": 1},
                     [_lot(value_eur=500.0, tenders_received=4),
                      _lot(value_eur=500.0, tenders_received=2)])


def test_the_register_block_is_only_for_a_register_contract():
    assert register_block({"title": "a TED contract"}) is None
    block = register_block({"source": "base-pt", "legal_basis": "Art. 20.º",
                            "modification_values": (1.0, 2.0)})
    assert block["legal_basis"] == "Art. 20.º" and block["modification_values"] == [1.0, 2.0]
    assert block["closing_date"] is None


def test_a_base_contracts_detail_carries_its_register_block_and_twins():
    # pylint: disable=import-outside-toplevel,protected-access
    from unittest.mock import MagicMock

    from src.data.graph.graph_contract_source import GraphContractSource
    ct = {"contract_key": "base-pt:1", "source": "base-pt", "title": "Lavandaria",
          "value_eur": 1000.0, "legal_basis": "Art. 20.º", "is_framework": False}
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    result = MagicMock()
    result.single.return_value = {"ct": ct, "a": {"name": "Câmara", "authority_id": "a-1"},
                                  "c": None, "cpv": None, "twins": [TED, BASE]}
    session.run.return_value = result
    src._neo4j.session.return_value.__enter__ = MagicMock(return_value=session)
    src._neo4j.session.return_value.__exit__ = MagicMock(return_value=False)
    out = src.get_contract_detail("base-pt:1")
    assert out["ted_notice_id"] is None and out["contract_key"] == "base-pt:1"
    assert out["source"] == "base-pt" and out["register"]["legal_basis"] == "Art. 20.º"
    assert out["twins"]["ted"]["ted_notice_id"] == "069439-2024"
    assert session.run.call_args.kwargs["nids"] == ["base-pt:1"]
