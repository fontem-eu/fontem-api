"""A contract published in TED and in BASE: one page, the register's reading
shown where the two disagree, and every such field named with both readings."""

from unittest.mock import MagicMock

from src.data.graph.contract_twins import (conflicts, cpv_related, register_block, source_url,
                                           register_priced, same_buyer, same_company, unify)
from src.data.graph.graph_contract_source import GraphContractSource


def _w(name, gmr_id=None, vat=None, same_as=()):
    return {"name": name, "gmr_id": gmr_id, "vat": vat, "same_as": list(same_as)}


def _a(name, authority_id=None, vat=None, same_as=()):
    return {"name": name, "authority_id": authority_id, "vat": vat, "same_as": list(same_as)}


BUYER = _a("Câmara Municipal de Sintra", "a-ted")
TED = {"ted_notice_id": "069439-2024", "contract_key": "proc-1", "value_eur": 1000.0,
       "procedure_type": "open", "tenders_received": 3, "award_criterion_type": "meat",
       "cpv": "45000000", "buyers": [BUYER],
       "winners": [_w("MEO - Serviços de Comunicações e Multimédia, S.A.", "g-ted")]}
BASE = {"contract_key": "base-pt:1", "source": "base-pt", "source_id": "11486932",
        "value_eur": 1000.0, "procedure_type": "open", "tenders_received": 3,
        "award_criterion_type": "meat", "cpv": "45233140", "signed_date": "2024-02-10",
        "legal_basis": "Art. 20.º", "buyers": [_a("Município de Sintra", "a-base")],
        "winners": [_w("Meo, SA", "g-base")]}


def _lot(**over):
    return {**BASE, **over}


def _detail(**over):
    """The TED contract's detail, as get_contract_detail builds it."""
    out = {"ted_notice_id": "069439-2024", "contract_key": "proc-1", "source": None,
           "value_eur": 1000.0, "cpv_main": "45000000",
           "procedure_type": "open",
           "authority": {"authority_id": "a-ted", "name": "Câmara Municipal de Sintra",
                         "name_original": None, "country": "PT"},
           "contractor": {"gmr_id": "g-ted", "name": TED["winners"][0]["name"], "country": "PT"},
           "supplier_not_disclosed": False,
           "integrity": {"procedure_type": "open", "tenders_received": 3,
                         "award_criterion_type": "meat", "is_single_bidder": False,
                         "integrity_red_flags": 0}}
    out.update(over)
    return out


def _fields(found):
    return {c["field"]: (c["ted"], c["base"]) for c in found}


def test_a_pair_that_agrees_is_one_contract_with_nothing_flagged():
    out = unify(_detail(), [TED, BASE])
    assert out["conflicts"] == []
    assert out["sources"] == ["ted", "base-pt"]
    assert out["value_eur"] == 1000.0
    assert out["authority"]["authority_id"] == "a-ted"
    assert [w["gmr_id"] for w in out["winners"]] == ["g-ted"]
    assert out["register"]["legal_basis"] == "Art. 20.º"
    assert out["register"]["source_url"].endswith("type=contratos&id=11486932")
    assert [lot["contract_key"] for lot in out["lots"]] == ["base-pt:1"]


def test_a_contract_with_no_twin_is_left_as_it_is():
    out = unify(_detail(), [])
    assert out["sources"] == ["ted"]
    assert out["conflicts"] == []
    assert out["lots"] == []
    assert unify(_detail(source="base-pt"), None)["sources"] == ["base-pt"]
    assert unify(_detail(), [TED])["value_eur"] == 1000.0


def test_the_lots_are_summed_against_the_procedure():
    assert not conflicts(TED, [_lot(value_eur=400.0), _lot(value_eur=600.0)])
    out = conflicts(TED, [_lot(value_eur=400.0), _lot(value_eur=1600.0)])
    assert out == [{"field": "value_eur", "ted": 1000.0, "base": 2000.0, "difference_pct": 100.0}]


def test_rounding_is_not_a_disagreement():
    assert not conflicts(TED, [_lot(value_eur=1009.0)])
    assert not conflicts({**TED, "value_eur": 50.0}, [_lot(value_eur=50.9)])


def test_a_disputed_value_shows_the_registers_and_keeps_teds_beside_it():
    out = unify(_detail(value_eur=1_000_000.0), [{**TED, "value_eur": 1_000_000.0}, _lot()])
    assert out["value_eur"] == 1000.0
    assert out["conflicts"] == [{"field": "value_eur", "ted": 1_000_000.0, "base": 1000.0,
                                 "difference_pct": -99.9}]


def test_a_value_only_the_register_states_fills_the_gap():
    out = unify(_detail(value_eur=None), [{**TED, "value_eur": None}, _lot()])
    assert out["value_eur"] == 1000.0
    assert out["conflicts"] == []


def test_the_registers_price_is_shown_even_where_the_two_agree():
    """Lists and totals read the register's price (_value_quality, point 4);
    the page names the same figure, flagged or not."""
    out = unify(_detail(), [TED, _lot(value_eur=1005.0)])
    assert out["value_eur"] == 1005.0
    assert out["conflicts"] == []


def test_teds_marks_about_its_own_value_go_with_it():
    out = unify(_detail(value_quarantine_reason="scale: x1000"), [TED, _lot()])
    assert out["value_quarantine_reason"] is None
    kept = unify(_detail(value_quarantine_reason="scale: x1000"), [TED])
    assert kept["value_quarantine_reason"] == "scale: x1000"


def test_a_list_row_takes_the_registers_price_and_drops_teds_marks():
    row = {"value_eur": 1_000_000.0, "value_low_confidence": True, "value_currency": "EUR",
           "value_quarantined": False, "estimated_value_eur": 900.0, "title": "x"}
    out = register_priced(dict(row), 1000.0)
    assert out["value_eur"] == 1000.0
    assert out["value_low_confidence"] is None
    assert out["value_currency"] is None
    assert out["value_quarantined"] is None
    # Not a mark about TED's award value: the estimate stays, labelled as one.
    assert out["estimated_value_eur"] == 900.0
    assert out["title"] == "x"
    assert register_priced(dict(row), None) == row


def test_one_company_under_two_records_is_one_winner():
    assert same_company(_w("A", "g1"), _w("B", "g1"))
    assert same_company(_w("A", "g1", same_as=["g2"]), _w("B", "g2"))  # SAME_AS, either way
    assert same_company(_w("A", "g1"), _w("B", "g2", same_as=["g1"]))
    assert same_company(_w("A", vat="PT 508 306 000"), _w("B", vat="PT508306000"))
    assert same_company(_w("Caixa Económica Montepio Geral"),
                        _w("CAIXA ECONÓMICA MONTEPIO GERAL, Caixa Económica Bancária, S.A."))
    assert same_company(_w("Hospital X, E. P. E."), _w("Hospital X, EPE"))
    assert not same_company(_w("Construções Silva, Lda"), _w("Construções Costa, Lda"))
    assert not same_company(_w("SA"), _w("Lda"))  # nothing but legal forms
    assert not same_company(_w("A2 Lda"), _w("A2 Comércio Lda"))  # too short to say


def test_one_company_spelt_two_ways_is_one_winner():
    pairs = [
        ("ABBOTT MEDICAL PORT. DIST. PROD.MED.",  # cut short
         "Abbott Medical Portugal — Distribuição de Produtos Médicos, Lda."),
        ("CRITICAL SOFWARE,S.A.", "Critical Software, S.A."),  # a typo
        ("4aid - Gestão de Projetos, Lda.", "4aid - Gestão de Projectos, Lda"),
        ("Linhas Gerais - Sociedade de Construções e Reabilitação Urbana, Lda",
         "Linhas Gerais – Sociedade de Construção e Reabilitação Urbana, LDA."),
        ("VPDOIS - Vestuário Prof.Proteção, Lda.",  # run together
         "VP Dois — Vestuário Profissional Proteção, Lda."),
        ("GE Healthcare Portugal, Sociedade Unipessoal, Lda",  # initials
         "GENERAL ELECTRIC HEALTHCARE PORTUGAL, SOC.UNIP.LDA"),
        ("Transporte Doentes Sta. Mónica", "Transporte de Doentes Santa Mónica Lda"),
        ("Mendes Gomes & C.ª Lda", "Mendes Gomes & Companhia, Lda."),
        ("J.C.N.F - Construçõse Lda", "JCNF - Construção, Lda"),
        ("Sérvulo & Associados - Sociedade de Advogados, S.P., R.L.",
         "SÉRVULO & ASSOCIADOS – SOCIEDADE DE ADVOGADOS, S.P., S.A."),
    ]
    for a, b in pairs:
        assert same_company(_w(a), _w(b)), (a, b)
    assert not same_company(_w("Correcta Metal, Lda."), _w("Correcta Comercial, Lda."))
    assert not same_company(_w("MC Medical, Lda."), _w("MEDICINALIA CORMEDICA"))
    assert not same_company(_w("General Electric Healthcare Portugal, Unipessoal, Lda."),
                            _w("Siemens Healthcare, Unipessoal, Lda."))
    assert not same_company(_w("A. R. M., SA"), _w("B. C. D., SA"))  # initials alone say nothing


def test_one_buyer_under_two_names_is_one_buyer():
    assert same_buyer(_a("Câmara Municipal de Sintra"), _a("Município de Sintra"))
    assert same_buyer(_a("SMAS de Mafra"),
                      _a("Serviços Municipalizados de Águas e Saneamento de Mafra - SMAS de Mafra"))
    assert same_buyer(_a("A", "a1", same_as=["a2"]), _a("B", "a2"))
    assert not same_buyer(_a("Câmara Municipal de Lisboa"), _a("Município do Porto"))
    assert not same_buyer(_a("Centro Hospitalar de Lisboa Ocidental, E. P. E."),
                          _a("Unidade Local de Saúde de Lisboa Ocidental, EPE"))


def test_a_disputed_winner_shows_the_registers_winners():
    base = _lot(winners=[_w("Meo, SA", "g-base"), _w("BMWT - Consultoria, Lda", "g-bmwt")])
    out = unify(_detail(), [TED, base])
    assert _fields(out["conflicts"]) == {"winners": (
        ["MEO - Serviços de Comunicações e Multimédia, S.A."],
        ["BMWT - Consultoria, Lda", "Meo, SA"])}
    assert [w["gmr_id"] for w in out["winners"]] == ["g-base", "g-bmwt"]
    assert out["contractor"]["gmr_id"] == "g-base"


def test_a_disputed_buyer_shows_the_registers_buyer():
    base = _lot(buyers=[_a("Unidade Local de Saúde do Alentejo Central, EPE", "a-uls")])
    ted = {**TED, "buyers": [_a("Hospital do Espírito Santo de Évora, E. P. E.", "a-hese")]}
    out = unify(_detail(), [ted, base])
    assert [c["field"] for c in out["conflicts"]] == ["buyer"]
    assert out["authority"]["authority_id"] == "a-uls"
    assert out["authority"]["name_original"] is None


def test_procedure_tenders_criterion_and_cpv_disagreements():
    ted = {**TED, "procedure_type": "restricted", "tenders_received": 1,
           "award_criterion_type": "price", "cpv": "34351100"}
    base = _lot(procedure_type="neg-w-call", tenders_received=8, cpv="50100000")
    assert _fields(conflicts(ted, [base])) == {
        "procedure_type": ("restricted", ["neg-w-call"]), "tenders_received": (1, 8),
        "award_criterion_type": ("price", "meat"), "cpv": ("34351100", "50100000")}


def test_disputed_integrity_fields_show_the_registers_and_the_flags_follow():
    ted = {**TED, "tenders_received": 1, "award_criterion_type": "price"}
    detail = _detail(integrity={"procedure_type": "open", "tenders_received": 1,
                                "award_criterion_type": "price", "is_single_bidder": True,
                                "is_price_only": True, "integrity_red_flags": 2})
    out = unify(detail, [ted, _lot(tenders_received=4)])
    integrity = out["integrity"]
    assert integrity["tenders_received"] == 4
    assert integrity["award_criterion_type"] == "meat"
    assert integrity["is_single_bidder"] is False
    assert integrity["is_price_only"] is False
    assert integrity["integrity_red_flags"] == 0


def test_cpv_granularity_is_not_a_disagreement():
    assert cpv_related("45000000", "45233140")
    assert cpv_related("45233140-7", "45200000")
    assert not cpv_related("34351100", "50100000")
    assert not cpv_related(None, "45000000")
    assert not conflicts(TED, [_lot(cpv="45233140")])


def test_ted_catch_all_procedures_and_multi_lot_fields_are_not_compared():
    assert not conflicts({**TED, "procedure_type": "oth-single"},
                         [_lot(procedure_type="neg-wo-call")])
    assert not conflicts({**TED, "tenders_received": 1, "cpv": "34351100"},
                         [_lot(value_eur=500.0, tenders_received=4, cpv="50100000"),
                          _lot(value_eur=500.0, tenders_received=2, cpv="50100000")])


def _flags(out):
    return {k: out["integrity"].get(k) for k in ("is_no_call", "is_non_open")}


def test_the_register_says_whether_there_was_a_call_where_ted_does_not():
    """TED: "other, single stage". France: "Appel d'offres ouvert"."""
    detail = _detail(procedure_type="oth-single", integrity={"procedure_type": "oth-single"})
    ted = {**TED, "procedure_type": "oth-single"}
    out = unify(detail, [ted, _lot(procedure_type="open")])
    assert out["procedure_type"] == "open"
    assert not out["conflicts"]
    assert _flags(out) == {"is_no_call": False, "is_non_open": False}
    detail = _detail(procedure_type="oth-single", integrity={"procedure_type": "oth-single"})
    out = unify(detail, [ted, _lot(procedure_type=None)])
    assert out["procedure_type"] == "oth-single"
    assert _flags(out) == {"is_no_call": None, "is_non_open": None}


def test_several_lots_keep_what_they_share_on_the_procedure_and_the_rest_per_lot():
    lots = [_lot(contract_key="base-pt:1", source_id="1", lot_title="Lote 1", value_eur=400.0),
            _lot(contract_key="base-pt:2", source_id="2", lot_title="Lote 2", value_eur=600.0,
                 winners=[_w("Meo, SA", "g-base")])]
    out = unify(_detail(), [TED, *lots])
    assert out["register"]["legal_basis"] == "Art. 20.º"
    assert out["register"]["lot_title"] is None
    assert out["register"]["source_url"] is None
    assert [(lot["lot_title"], lot["value_eur"]) for lot in out["lots"]] == [
        ("Lote 1", 400.0), ("Lote 2", 600.0)]
    assert out["lots"][1]["source_url"].endswith("id=2")
    assert out["integrity"]["tenders_received"] == 3  # TED's: the lots are not one reading


def test_the_register_block_is_only_for_a_register_contract():
    assert register_block({"title": "a TED contract"}) is None
    block = register_block({"source": "base-pt", "legal_basis": "Art. 20.º",
                            "modification_values": (1.0, 2.0)})
    assert block["legal_basis"] == "Art. 20.º"
    assert block["modification_values"] == [1.0, 2.0]
    assert block["closing_date"] is None
    assert block["source_url"] is None


def _source(row):
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    result = MagicMock()
    result.single.return_value = row
    session.run.return_value = result
    # pylint: disable-next=protected-access
    src._neo4j.session.return_value.__enter__ = MagicMock(return_value=session)
    # pylint: disable-next=protected-access
    src._neo4j.session.return_value.__exit__ = MagicMock(return_value=False)
    return src, session


def test_a_base_contracts_link_opens_the_pairs_one_page():
    ted_ct = {"contract_key": "proc-1", "ted_notice_id": "069439-2024", "title": "Lavandaria",
              "value_eur": 1_000_000.0, "procedure_type": "open", "tenders_received": 3}
    src, session = _source({"ct": ted_ct, "a": {"name": "Câmara", "authority_id": "a-ted"},
                            "c": {"gmr_id": "g-ted", "name": "MEO"}, "cpv": None,
                            "twins": [{**TED, "value_eur": 1_000_000.0}, BASE]})
    out = src.get_contract_detail("base-pt:1")
    assert session.run.call_args.kwargs["nids"] == ["base-pt:1"]
    assert "COVERED_BY]->(up:Contract)" in session.run.call_args.args[0]
    assert out["ted_notice_id"] == "069439-2024"
    assert out["sources"] == ["ted", "base-pt"]
    assert out["value_eur"] == 1000.0
    assert out["register"]["legal_basis"] == "Art. 20.º"
    assert [c["field"] for c in out["conflicts"]] == ["value_eur"]


def test_a_base_contract_alone_is_its_own_page():
    ct = {"contract_key": "base-pt:9", "source": "base-pt", "source_id": "9", "title": "Obras",
          "value_eur": 50.0, "legal_basis": "Art. 20.º"}
    src, _ = _source({"ct": ct, "a": {"name": "Câmara", "authority_id": "a-1"},
                      "c": None, "cpv": None, "twins": []})
    out = src.get_contract_detail("base-pt:9")
    assert out["ted_notice_id"] is None
    assert out["contract_key"] == "base-pt:9"
    assert out["sources"] == ["base-pt"]
    assert out["conflicts"] == []
    assert out["lots"] == []
    assert out["register"]["source_url"].endswith("id=9")


def test_decps_page_goes_by_the_id_as_published():
    """The contract id is cleaned for our URLs; the register's page is not."""
    ct = {"source": "decp-fr", "source_id": "217102025CLR13-06_45--2025-01-02-a1b2c3",
          "source_ids": ["217102025*CLR13*06_45@2025-01-02", "217102025X"]}
    assert source_url(ct) == (
        "https://colibre.fr/marches/217102025%2ACLR13%2A06_45")
    block = register_block(ct)
    assert block["source_ids"] == ct["source_ids"]
    assert block["price_form"] is None
    assert source_url({"source": "decp-fr"}) is None


# France's DECP names no procedure: what is linked may be a part of the award.

def _decp(**over):
    return {**BASE, "contract_key": "decp-fr:1", "source": "decp-fr", "value_eur": 400.0, **over}


def test_decp_lots_leave_teds_price_and_winners_alone():
    ted = {**TED, "winners": [_w("Colas", "g1"), _w("Eiffage", "g2"), _w("Eurovia", "g3")]}
    out = unify(_detail(value_confidence=0.9),
                [ted, _decp(winners=[_w("Colas France", "g1")]),
                 _decp(contract_key="decp-fr:2", winners=[_w("Vinci", "g9")])])
    assert out["sources"] == ["ted", "decp-fr"]
    assert out["conflicts"] == []
    assert out["value_eur"] == 1000.0
    assert out["value_confidence"] == 0.9
    assert [w["name"] for w in out["winners"]] == ["Colas", "Eiffage", "Eurovia"]
    assert [lot["value_eur"] for lot in out["lots"]] == [400.0, 400.0]


def test_decp_prices_an_award_ted_does_not_or_does_not_trust():
    unpriced = {**TED, "value_eur": None}
    assert unify(_detail(value_eur=None), [unpriced, _decp()])["value_eur"] == 400.0
    doubted = unify(_detail(value_eur=9e12, value_low_confidence=True),
                    [{**TED, "value_eur": 9e12}, _decp()])
    assert doubted["value_eur"] == 400.0
    assert doubted["value_low_confidence"] is None
    ceiling = _decp(value_eur=5e9, value_low_confidence=True)
    assert unify(_detail(value_eur=None), [unpriced, ceiling])["value_eur"] is None


def test_decp_is_compared_as_one_contract_against_one_and_never_on_the_price():
    one = _decp(tenders_received=5, winners=[_w("MEO", "g-ted")])
    assert _fields(conflicts(TED, [one])) == {"tenders_received": (3, 5)}
    assert not conflicts({**TED, "winners": [*TED["winners"], _w("Vodafone", "g8")]}, [one])
