"""load_base_pt: one BASE record -> the events that put it in the graph.

The records below follow the IMPIC bulk JSON field for field. No network,
no Neo4j: the known-authorities map and the event log are doubles.
"""

import json
import zipfile

import pytest
from fontem_event_schemas import validate

from src.etl import gmr_id
from src.etl import load_base_pt as b

BUYER_NIF = "509574513"  # A. R. M. - Águas e Resíduos da Madeira (valid NIF)
WINNER_NIF = "500326517"
LOSER_NIF = "511005083"


def _rec(**over):
    rec = {
        "idcontrato": "11486932", "idprocedimento": "7256/2025", "nAnuncio": "7256/2025",
        "tipoContrato": ["Aquisição de serviços"], "tipoprocedimento": "Concurso público",
        "objectoContrato": "Prestação de Serviços de Exploração da Lavandaria",
        "adjudicante": [{"nifEntContrato": BUYER_NIF, "descEntContrato": "A. R. M., SA"}],
        "adjudicatarios": [{"nifEntContrato": WINNER_NIF, "descEntContrato": "CJR, Lda"}],
        "dataPublicacao": "09/06/2025", "dataCelebracaoContrato": "05/06/2025",
        "dataDecisaoAdjudicacao": "20/05/2025", "precoContratual": "236343,29",
        "precoBaseProcedimento": 250000, "CPV": [{"cpvID": "98310000-9"}],
        "prazoExecucao": "365 dias", "NUTs": ["PT300 - Região Autónoma da Madeira"],
        "concorrentes": [f"{WINNER_NIF}-CJR, Lda",
                         f"{LOSER_NIF}-Mendes Gomes & Companhia, Lda."],
        "numAcordoQuadro": "", "TipoMEC": "PRR - Plano de Recuperação",
        "estadoContrato": "Celebrado",
    }
    rec.update(over)
    return rec


@pytest.mark.parametrize("nif,ok", [(BUYER_NIF, True), ("509574514", False), ("12345", False)])
def test_nif_check_digit(nif, ok):
    assert b.nif_valid(nif) is ok


def test_dates_amounts_and_procedures():
    assert b.iso_date("05/06/2025") == "2025-06-05"
    assert b.iso_date("") is None
    assert b.amount("236.343,29") == 236343.29
    assert b.amount(250000) == 250000.0
    assert b.procedure_type("Concurso público") == "open"
    assert b.procedure_type("Ajuste Direto Regime Geral") == "neg-wo-call"
    assert b.procedure_type("Consulta Prévia Simplificada") == "neg-wo-call"
    assert b.procedure_type("Ao abrigo de acordo-quadro (art.º 259.º)") is None


def test_a_company_nif_names_the_company():
    s = b.supplier(f"PT{WINNER_NIF}", "CJR, Lda", BUYER_NIF)
    assert s.gmr_id == gmr_id.from_national_id("PRT", WINNER_NIF)
    assert (s.vat, s.registered_as, s.natural_person) == (f"PT{WINNER_NIF}", WINNER_NIF, False)


def test_a_foreign_vat_names_a_foreign_company():
    s = b.supplier("ESB12345678", "Rolls-Royce Solutions Iberica SL", BUYER_NIF)
    assert s.vat == "ESB12345678"
    assert s.country == "ESP"
    assert not s.natural_person


def test_no_nif_and_a_legal_form_is_a_company_by_name():
    s = b.supplier("-", "ROLLS-ROYCE SOLUTIONS IBERICA SL", BUYER_NIF)
    assert not s.natural_person
    assert s.gmr_id == gmr_id.from_name("PRT", "ROLLS-ROYCE SOLUTIONS IBERICA SL")


def test_no_nif_and_no_legal_form_is_a_person_kept_apart_per_buyer():
    here = b.supplier("-", "Filomena Guimarães Ferreira", BUYER_NIF)
    again = b.supplier("-", "FILOMENA GUIMARÃES FERREIRA", BUYER_NIF)
    elsewhere = b.supplier("-", "Filomena Guimarães Ferreira", "600075974")
    assert here.natural_person
    assert here.gmr_id == again.gmr_id != elsewhere.gmr_id
    assert here.vat is None
    assert here.registered_as is None
    _, _, _, payload = here.event()
    assert payload["entity_kind"] == "NATURAL_PERSON"
    assert payload["name"] == "Filomena Guimarães Ferreira"
    validate("UpsertCompany", 1, payload)


def test_a_person_is_named_in_the_contract_like_any_supplier():
    rec = _rec(adjudicatarios=[{"nifEntContrato": "-", "descEntContrato": "Mónica Gonçalves"}],
               concorrentes=[])
    contract = b.events_for(rec, {}, set())[-1][3]
    assert [p["name"] for p in contract["parties"]] == ["Mónica Gonçalves"]


def test_a_record_yields_buyer_suppliers_and_contract_all_valid():
    new = set()
    events = b.events_for(_rec(), {}, new)
    kinds = [e[0] for e in events]
    assert kinds == ["UpsertAuthority", "UpsertCompany", "UpsertCompany", "UpsertContract"]
    for event_type, _, _, payload in events:
        validate(event_type, 1, payload)
    contract = events[-1][3]
    assert events[-1][1] == "http://data.fontem.eu/id/Contract/base-pt:11486932"
    assert contract["source"] == "base-pt"
    assert contract["contract_key"] == "base-pt:11486932"
    assert contract["value_eur"] == 236343.29
    assert contract["signed_date"] == "2025-06-05"
    assert contract["procedure_type"] == "open"
    assert contract["cpv"] == "98310000"
    assert contract["nuts"] == "PT300"
    assert contract["execution_days"] == 365
    assert contract["tenders_received"] == 2
    assert contract["eu_funded"] is True
    roles = {p["role"]: p["company_gmr_id"] for p in contract["parties"]}
    assert roles == {"winner": gmr_id.from_national_id("PRT", WINNER_NIF),
                     "named_tenderer": gmr_id.from_national_id("PRT", LOSER_NIF)}
    assert len(new) == 1


def test_a_buyer_the_graph_knows_is_reused_and_not_announced():
    events = b.events_for(_rec(), {BUYER_NIF: "ted-authority-1"}, set())
    assert [e[0] for e in events][0] == "UpsertCompany"
    assert events[-1][3]["authority_id"] == "ted-authority-1"


class _Batch:
    def __init__(self, sink):
        self.sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def upsert(self, event_type, *, iri, domain, payload):  # pylint: disable=unused-argument
        self.sink.append(event_type)


class _Log:
    def __init__(self):
        self.events = []

    def batch(self, *_args, **_kw):
        return _Batch(self.events)


def test_an_unchanged_record_is_not_emitted_again(tmp_path):
    path = tmp_path / "contratos2025.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Contratos2025.json", json.dumps([_rec(), _rec(idcontrato="2")]))
    state, log = b.State(None, tmp_path / "state"), _Log()
    first = b.load_year(path, 2025, log, state, {})
    assert first["emitted"] == 2
    assert first["events"] == len(log.events)
    # one buyer, two suppliers, two contracts: each entity announced once
    assert sorted(log.events) == ["UpsertAuthority", "UpsertCompany", "UpsertCompany",
                                  "UpsertContract", "UpsertContract"]
    again = b.load_year(path, 2025, _Log(), state, {})
    assert again == {"records": 2, "emitted": 0, "unchanged": 2, "events": 0, "known_before": 2}


def test_html_entities_in_the_bulk_files_are_decoded():
    # 2.6% of BASE party names arrive HTML-escaped ("&amp;"); the graph and the
    # name-keyed ids must hold the text, not the markup.
    rec = _rec(adjudicatarios=[{"nifEntContrato": "-",
                                "descEntContrato": "Pedro Falcão &amp; Associados, Lda"}],
               objectoContrato="Fornecimento de &quot;kits&quot; de diagnóstico",
               adjudicante=[{"nifEntContrato": BUYER_NIF, "descEntContrato": "A. R. M. &amp; Cª"}],
               concorrentes=[])
    events = b.events_for(rec, {}, set())
    authority, company, contract = (e[3] for e in events)
    assert authority["name"] == "A. R. M. & Cª"
    assert company["name"] == "Pedro Falcão & Associados, Lda"
    assert company["gmr_id"] == gmr_id.from_name("PRT", "Pedro Falcão & Associados, Lda")
    assert contract["title"] == 'Fornecimento de "kits" de diagnóstico'


def _contract(rec):
    events = b.events_for(rec, {}, set())
    validate("UpsertContract", 1, events[-1][3])
    return events[-1][3]


@pytest.mark.parametrize("price, reason", [("-207000,00", "concession_negative"),
                                           ("0", "zero_value")])
def test_a_price_that_is_not_one_is_withheld_and_the_estimate_kept(price, reason):
    """A negative price is a concession fee paid to the buyer (a bar, a sale
    of scrap) or a sign error; a 0 discloses nothing. TED withholds both."""
    contract = _contract(_rec(precoContratual=price))
    assert "value_eur" not in contract
    assert "current_value" not in contract
    assert (contract["value_quality_flag"], contract["value_quarantined"],
            contract["value_quarantine_reason"]) == (reason, True, reason)
    assert contract["base_price_eur"] == 250000.0


def test_a_record_naming_no_winner_awarded_nothing():
    contract = _contract(_rec(adjudicatarios=[]))
    assert "value_eur" not in contract
    assert "value_quarantined" not in contract
    assert contract["value_quality_flag"] == "no_awarded_value"
    assert {p["role"] for p in contract["parties"]} == {"named_tenderer"}


def test_a_healthy_price_carries_no_mark_and_a_negative_restatement_is_ignored():
    contract = _contract(_rec())
    assert contract["value_eur"] == 236343.29
    assert contract["value_currency"] == "EUR"
    assert "value_quality_flag" not in contract
    assert b.value_marks(100.0, -5.0, True)["current_value"] is None
    assert b.value_marks(100.0, 130.0, True)["current_value"] == 130.0


def test_a_url_in_a_party_name_is_page_furniture_not_name():
    rec = _rec(adjudicatarios=[{"nifEntContrato": "-", "descEntContrato":
                                "PEDRO MIGUEL DE AZEVEDO PINTO https://www.base.gov.pt/"
                                "base2-backoffice/images/icons/cross.png"}], concorrentes=[])
    assert [p["name"] for p in _contract(rec)["parties"]] == ["PEDRO MIGUEL DE AZEVEDO PINTO"]


def test_the_digest_does_not_depend_on_which_record_met_the_buyer_first():
    """A new buyer is announced with its first record only, so a digest that
    counted the announcement changed by the next run: 45,709 unchanged
    contracts were sent again every week."""
    first = b.events_for(_rec(), {}, set())
    later = b.events_for(_rec(), {BUYER_NIF: b.authority_id_for(BUYER_NIF, None, {})}, set())
    assert [e[0] for e in first][0] == "UpsertAuthority"
    assert len(later) == len(first) - 1
    assert b.digest(first) == b.digest(later)


@pytest.mark.parametrize("typed, title", [
    ("Aquisição de serviços<br/>de limpeza", "Aquisição de serviços de limpeza"),
    ("Obras  <BR> \n na escola<br />", "Obras na escola"),
    ("Aquisição&lt;br/&gt;de papel", "Aquisição de papel"),
    ("Ampolas (600mcg<>1ml)", "Ampolas (600mcg<>1ml)"),
    ("moeda de coleção <o mundo digital>", "moeda de coleção <o mundo digital>"),
])
def test_a_line_break_typed_into_a_title_becomes_a_space(typed, title):
    # 3,760 BASE titles in prod carried a raw "<br/>" (2026-12-16); other
    # angle brackets are text ("600mcg<>1ml", "<o mundo digital>").
    assert _contract(_rec(objectoContrato=typed))["title"] == title


def test_an_empty_year_file_is_loaded_as_nothing_and_called_broken(tmp_path):
    """IMPIC's update of 2026-12-13 shipped 9 yearly files as 172 empty bytes."""
    full = tmp_path / "contratos2024.zip"
    with zipfile.ZipFile(full, "w") as z:
        z.writestr("Contratos2024.json", json.dumps([_rec(), _rec(idcontrato="2")]))
    state = b.State(None, tmp_path / "state")
    first = b.load_year(full, 2024, _Log(), state, {})
    assert b.shortfall(first) is None
    empty = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty, "w") as z:
        z.writestr("Contratos2024.json", "[]")
    counts = b.load_year(empty, 2024, _Log(), state, {})
    assert counts["records"] == 0
    assert counts["known_before"] == 2
    assert b.shortfall(counts) == "no records"
    # Nothing was forgotten: the full file afterwards changes nothing.
    assert b.load_year(full, 2024, _Log(), state, {})["emitted"] == 0


def test_a_year_far_shorter_than_before_is_called_broken():
    assert b.shortfall({"records": 40, "known_before": 100}) == "40 records, 100 loaded before"
    assert b.shortfall({"records": 60, "known_before": 100}) is None
    assert b.shortfall({"records": 3, "known_before": 0}) is None
