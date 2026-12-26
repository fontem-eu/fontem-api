"""load_base_pt beyond the award: the procedure, its notice, the lots, the
modifications, invited firms, subcontractors, and suppliers under their country.

Records follow the IMPIC bulk files field for field; no network, no Neo4j.
"""

import json

from fontem_event_schemas import validate

from src.etl import base_pt_companions as companions
from src.etl import gmr_id
from src.etl import load_base_pt as b
from tests.test_load_base_pt import BUYER_NIF, WINNER_NIF, _rec

INVITED_NIF = "511005083"


def _full(**over):
    rec = _rec(
        fundamentacao="Artigo 20.º, n.º 1, alínea d) do CCP",
        regime="Código dos Contratos Públicos",
        fundamentAjusteDireto=None, ProcedimentoCentralizado="Não", compraConjunta="Não",
        ContratEcologico="Sim", numAcordoQuadro="5715196",
        DescrAcordoQuadro="AQ 08/2021 - combustíveis", dataFechoContrato="31/12/2025",
        tipoFimContrato="Cumprimento",
        CausasAlteraPreco="Revisão de preços",
        linkPecasProc="https://example.invalid/pecas", precoEstimadoProc="0.0",
        precoBaseProcedimento="250000.0", PrecoTotalEfetivo="0.0",
        Lotes=[{"numLot": "1", "designacaoLote": "Lote 1 - Lavandaria",
                "NumPropostas": "3", "criterioAdjudicacaoTipo": "Multifator"}],
        adjudicatarios=[{"nifEntContrato": WINNER_NIF, "descEntContrato": "CJR, Lda",
                         "codPaisEntContrato": "PRT", "adjudicatarioPME": "Sim",
                         "NUTsCod": "PT196"}],
        adjudicante=[{"nifEntContrato": BUYER_NIF, "descEntContrato": "A. R. M., SA",
                      "tipoEntidade": "Organismo de direito público",
                      "atividadeEntidade": "Ambiente", "NUTsCod": "PT300"}],
        entidadesConvidadas=[{"NIPCEntidade": INVITED_NIF, "Entidade": "Mendes Gomes, Lda",
                              "AliasPais": "PRT"},
                             {"NIPCEntidade": WINNER_NIF, "Entidade": "CJR, Lda",
                              "AliasPais": "PRT"}],
        concorrentes=[])
    rec.update(over)
    return rec


NOTICES = {"7256/2025": companions.Notice(published="2025-03-01", deadline="2025-03-31", days=30,
                                          url="https://example.invalid/dr.pdf",
                                          documents_url="https://example.invalid/notice-docs")}
MODS = {"11486932": [
    companions.Modification(date="2025-07-01", price=240000.0, ground="Trabalhos complementares",
                            days=None),
    companions.Modification(date="2025-09-01", price=251000.0, ground="Revisão", days=400,
                            subcontractors=(("509257585", "Construgomes, S.A."),)),
]}


def _events(rec=None):
    return b.events_for(rec or _full(), {}, set(), NOTICES, MODS)


def test_every_event_of_a_full_record_validates():
    for event_type, _, _, payload in _events():
        validate(event_type, 1, payload)


def test_the_procedure_notice_and_lots_are_on_the_contract():
    c = _events()[-1][3]
    assert c["legal_basis"].startswith("Artigo 20.º")
    assert c["legal_regime"].startswith("Código")
    assert c["is_green"] is True
    assert c["is_centralised"] is False
    assert (c["notice_publication_date"], c["submission_deadline"], c["submission_days"]) == (
        "2025-03-01", "2025-03-31", 30)
    assert c["notice_url"] == "https://example.invalid/dr.pdf"
    assert c["documents_url"] == "https://example.invalid/pecas"  # the contract's own link first
    assert (c["tenders_received"], c["award_criterion_type"]) == (3, "meat")
    assert c["lot_title"] == "Lote 1 - Lavandaria"
    assert (c["framework_id"], c["framework_id_source"]) == ("base-pt:5715196", "base-pt")
    assert c["closing_date"] == "2025-12-31"
    assert c["end_reason"] == "Cumprimento"


def test_a_zero_price_is_not_a_price():
    c = _events()[-1][3]
    assert c["base_price_eur"] == 250000.0
    assert "estimated_value_eur" not in c
    assert "effective_price_eur" not in c


def test_modifications_restate_the_value():
    c = _events()[-1][3]
    assert c["value_eur"] == 236343.29
    assert c["current_value"] == 251000.0
    assert c["modification_count"] == 2
    assert c["modification_dates"] == ["2025-07-01", "2025-09-01"]
    assert c["modification_values"] == [240000.0, 251000.0]
    assert c["modified_execution_days"] == 400


def test_parties_carry_sme_seat_invitations_and_subcontractors():
    events = _events()
    contract = events[-1][3]
    roles = [(p["role"], p.get("sme")) for p in contract["parties"]]
    assert roles == [("winner", True), ("invited", None), ("invited", None),
                     ("subcontractor", None)]
    winner = gmr_id.from_national_id("PRT", WINNER_NIF)
    company = next(p for t, _, _, p in events if t == "UpsertCompany" and p["gmr_id"] == winner)
    assert company["nuts"] == "PT196"
    authority = next(p for t, _, _, p in events if t == "UpsertAuthority")
    assert (authority["authority_type"], authority["main_activity"], authority["nuts"]) == (
        "Organismo de direito público", "Ambiente", "PT300")


def test_a_supplier_without_a_nif_is_keyed_in_its_own_country():
    s = b.supplier("-", "Rolls-Royce Solutions Iberica SL", BUYER_NIF, "ESP")
    assert s.country == "ESP"
    assert s.gmr_id == gmr_id.from_name("ESP", "Rolls-Royce Solutions Iberica SL")
    assert b.supplier("-", "Acme SL", BUYER_NIF, "xx").gmr_id == gmr_id.from_name("PRT", "Acme SL")
    person = b.supplier("-", "Ana Lima", BUYER_NIF, "ESP")
    assert person.natural_person
    assert person.country == "ESP"


def test_without_companion_files_the_contract_is_as_before():
    c = b.events_for(_full(), {}, set())[-1][3]
    assert "notice_url" not in c
    assert "modification_count" not in c
    assert "current_value" not in c  # the sink makes the award value current


def test_the_notice_index_keeps_the_first_publication_and_the_latest_deadline(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps([
        {"nAnuncio": "1/2025", "dataPublicacao": "2025-01-10", "DataLimitePropostas": "2025-02-10",
         "PrazoPropostas": 31, "url": "u1", "PecasProcedimento": "d1"},
        {"nAnuncio": "1/2025", "dataPublicacao": "2025-01-20", "DataLimitePropostas": "2025-02-20",
         "PrazoPropostas": 41, "url": "u2", "PecasProcedimento": None},
    ]))
    n = companions.notice_index([tmp_path / "a.json"])["1/2025"]
    assert (n.published, n.deadline, n.days, n.url, n.documents_url) == (
        "2025-01-10", "2025-02-20", 41, "u1", "d1")


def test_the_modification_index_orders_by_date_and_reads_wrapped_files(tmp_path):
    (tmp_path / "m.json").write_text(json.dumps({"modificacoes": [
        {"idcontrato": 7, "modifContratoData": "01/09/2025 00:00:00",
         "modifContratoPrecoAlterado": "200.0", "modifContratoFundamento": "B",
         "modifPrazoExecucao": "30"},
        {"idcontrato": 7, "modifContratoData": "01/07/2025 00:00:00",
         "modifContratoPrecoAlterado": "0.0", "modifContratoFundamento": "A",
         "modifEntidadesSubcontrat": [{"NIPCEntidade": "509257585", "Entidade": "Sub, SA"}]},
    ]}))
    mods = companions.modification_index([tmp_path / "m.json"])["7"]
    assert [(m.date, m.price, m.ground) for m in mods] == [
        ("2025-07-01", None, "A"), ("2025-09-01", 200.0, "B")]
    assert mods[0].subcontractors == (("509257585", "Sub, SA"),)
    assert mods[1].days == 30


def test_a_companion_file_without_records_yields_none(tmp_path):
    (tmp_path / "e.json").write_text(json.dumps({"total": 0}))
    assert not companions.notice_index([tmp_path / "e.json"])
