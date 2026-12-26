"""Whose number a document prints (src/infofin/issuers.py). The names and the
mistakes are real ones of the study of 2026-12-21."""
# pylint: disable=redefined-outer-name
from __future__ import annotations

import psycopg
import pytest

from src.etl import load_info_financiere as job
from src.infofin import cache, graph, index, issuers, reading
from tests.test_info_financiere import _Graph, _Log, record
from tests.test_ted_notices import DSN, needs_db


@pytest.mark.parametrize("one, other, want", [
    ("AIR LIQUIDE", "Air Liquide S.A.", 1.0),
    ("IGE+XAO", "IGE XAO", 1.0),
    ("MICHELIN", "Compagnie Générale des Établissements Michelin", issuers.CONTAINED),
    ("PSA PEUGEOT CITROEN", "PEUGEOT S.A.", issuers.CONTAINED),
    ("TOTAL CAPITAL", "TOTAL S.A.", issuers.CONTAINED),
])
def test_a_name_is_known_with_or_without_its_legal_form(one, other, want):
    assert issuers.alike(one, other) == want


@pytest.mark.parametrize("one, other", [
    ("BNP PARIBAS HOME LOAN SFH", "PRICEWATERHOUSECOOPERS AUDIT"),
    ("AXA BANQUE", "AXA"),          # three letters in common say nothing
    ("SA", "SE"),
    ("", "AXA"),
])
def test_other_names_are_not_alike(one, other):
    assert issuers.alike(one, other) < issuers.ALIKE


def company(value, gmr_id, name, *aliases, lei="L"):
    """A row of the graph's answer."""
    return {"value": value, "gmr_id": gmr_id, "name": name, "aliases": list(aliases), "lei": lei}


@pytest.fixture
def conn():
    """A store with units and what their documents print."""
    with psycopg.connect(DSN, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS infofin CASCADE")
        index.ensure_schema(connection)
        cache.ensure_schema(connection)
        graph.ensure_schema(connection)
        reading.ensure_schema(connection)
        yield connection


def filed(conn, issuer: str, *documents: list[str], country="FRA", page=1, lei=None) -> None:
    """Units of an issuer, one per document, each printing these numbers there."""
    for i, sirens in enumerate(documents):
        file = f"MKW/{issuer}/{i}.pdf"
        index.write(conn, [{**record("old"), "uin_idt_uin": f"{issuer}-{i}",
                            "identificationsociete_iso_nom_soc": issuer,
                            "identificationsociete_iso_cd_isi": None,
                            "identificationsociete_iso_cd_lei": lei,
                            "fichierdecontenu_inf_fic_nom": file}])
        conn.execute("INSERT INTO infofin.doc_read (file, reader, status) VALUES (%s, 1, 'read')",
                     (file,))
        conn.cursor().executemany(
            "INSERT INTO infofin.doc_number (file, kind, country, value, cue, times, page) "
            "VALUES (%s, 'register', %s, %s, 'rcs', 1, %s)",
            [(file, country, s, page) for s in sirens])


def names(conn, *registered) -> dict[str, tuple[str, str]]:
    """{issuer: (company, number)}"""
    found = issuers.named(conn, _Graph(registered=registered))
    return {issuer: (n.gmr_id, n.number) for issuer, n in found.items()}


@needs_db
def test_the_auditors_number_does_not_name_the_issuer(conn):
    filed(conn, "ROCAMAT", ["672006483"], ["672006483", "572086577"])
    assert names(conn, company("672006483", "pwc", "PRICEWATERHOUSECOOPERS AUDIT"),
                 company("572086577", "rocamat", "Rocamat")) == {
                     "ROCAMAT": ("rocamat", "FRA 572086577")}


@needs_db
def test_a_former_name_names_it_and_the_record_with_an_lei_is_taken(conn):
    filed(conn, "PAGES JAUNES GROUPE", ["552028425"])
    rows = [company("552028425", "twin", "Solocal", lei=None),
            company("552 028 425", "solocal", "SOLOCAL GROUP SE", "PAGES JAUNES GROUPE")]
    assert names(conn, *rows) == {"PAGES JAUNES GROUPE": ("solocal", "FRA 552028425")}


@needs_db
def test_a_subsidiary_is_not_its_parent(conn):
    total = company("542051180", "total", "TOTAL S.A.")
    capital = company("428292023", "capital", "TOTAL CAPITAL")
    filed(conn, "TOTAL CAPITAL", ["542051180"], ["542051180", "428292023"])
    assert names(conn, total, capital) == {"TOTAL CAPITAL": ("capital", "FRA 428292023")}


@needs_db
def test_two_that_fit_as_well_are_left_alone_unless_one_is_printed_far_more(conn):
    sas, renault = company("780129987", "sas", "RENAULT SAS"), company("441639465", "sa", "RENAULT")
    filed(conn, "RENAULT", ["780129987"], ["780129987"], ["441639465"])
    assert not names(conn, sas, renault)
    filed(conn, "Renault", *[["441639465"]] * 5, ["780129987"])
    assert names(conn, sas, renault) == {"Renault": ("sa", "FRA 441639465")}


@needs_db
def test_a_number_deep_in_a_few_documents_is_another_companys(conn):
    listed = company("34161590", "bv", "MORGAN STANLEY B.V.")
    filed(conn, "MORGAN STANLEY", ["34161590"], *[[]] * 19, country="NLD", page=71)
    assert not names(conn, listed)
    filed(conn, "MORGAN STANLEY B.V.", ["34161590"], *[[]] * 19, country="NLD", page=71)
    assert names(conn, listed) == {"MORGAN STANLEY B.V.": ("bv", "NLD 34161590")}


@needs_db
def test_a_name_that_only_holds_the_other_takes_several_documents(conn):
    perceva = company("500208152", "perceva", "PERCEVA")
    filed(conn, "PERCEVA HOLDING", ["500208152"], [])
    assert not names(conn, perceva)
    filed(conn, "PERCEVA GROUPE", *[["500208152"]] * 3)
    assert names(conn, perceva) == {"PERCEVA GROUPE": ("perceva", "FRA 500208152")}


@needs_db
def test_a_name_dila_gives_to_several_companies_names_none(conn):
    filed(conn, "HSBC", *[["775670284"]] * 3)
    assert not names(conn, company("775670284", "france", "HSBC CONTINENTAL EUROPE"))


@needs_db
def test_german_courts_give_the_same_number_to_several_companies(conn):
    filed(conn, "SOCIETE GENERALE EFFEKTEN", ["HRB 32283"], country="DEU")
    assert names(conn, company("HRB 32283", "a-other", "sokabe UG"),
                 company("HRB 32283", "sg", "Société Générale Effekten GmbH")) == {
                     "SOCIETE GENERALE EFFEKTEN": ("sg", "DEU HRB 32283")}


@needs_db
def test_a_british_number_is_one_with_or_without_its_zero(conn):
    filed(conn, "SEGRO PLC", ["167591"], ["00167591"], country="GBR")
    assert names(conn, company("00167591", "segro", "SEGRO PUBLIC LIMITED COMPANY")) == {
        "SEGRO PLC": ("segro", "GBR 167591")}


@needs_db
def test_a_number_many_issuers_print_is_no_issuers(conn, monkeypatch):
    monkeypatch.setattr(issuers, "MANY", 2)
    for issuer in ("ALPHA CONSEIL", "BETA", "GAMMA"):
        filed(conn, issuer, ["380129866"])
    assert not names(conn, company("380129866", "alpha", "ALPHA CONSEIL"))


@needs_db
def test_the_graph_step_files_every_unit_of_a_named_issuer(conn):
    filed(conn, "ROCAMAT", ["572086577"], [])
    log = _Log()
    held = _Graph(registered=[company("572086577", "rocamat", "Rocamat")])
    counts = job.step_graph(conn, held, log)
    assert (counts["by_printed_number"], counts["with_company"]) == (2, 2)
    assert {e["company_gmr_id"] for e in log.events} == {"rocamat"}
    assert job.step_graph(conn, held, log)["emitted"] == 0


SCI_LEI = "969500BCDBDK42PWJA29"
ATLAND = company("598500775", "atland", "ATLAND")
SCI = ("sci", "799 090 204")


def overruled(conn, *registered, held=SCI) -> dict[str, tuple[str, str]]:
    """{lei: (company, number)} of the LEIs the issuers' documents overrule."""
    found = issuers.documents(conn, _Graph({SCI_LEI: held}, registered=registered)).overruled
    return {lei: (n.gmr_id, n.number) for lei, n in found.items()}


@needs_db
def test_an_lei_whose_company_no_document_prints_gives_way_to_the_one_they_name(conn):
    """FONCIERE ATLAND's documents print ATLAND's SIREN; none of its or ATLAND's
    print the SCI's, whose LEI DILA gave both."""
    filed(conn, "FONCIERE ATLAND", *[["598500775"]] * 3, lei=SCI_LEI)
    filed(conn, "ATLAND", ["377751425"], [], lei=SCI_LEI)
    assert overruled(conn, ATLAND) == {SCI_LEI: ("atland", "FRA 598500775")}


@needs_db
def test_an_lei_any_of_whose_issuers_print_its_companys_number_stands(conn):
    filed(conn, "FONCIERE ATLAND", *[["598500775"]] * 3, lei=SCI_LEI)
    filed(conn, "SCI FONCIERE ATLAND STAINS", ["799090204"], lei=SCI_LEI)
    assert not overruled(conn, ATLAND)


@needs_db
def test_an_lei_two_issuers_overrule_toward_two_companies_stands(conn):
    filed(conn, "FONCIERE ATLAND", *[["598500775"]] * 3, lei=SCI_LEI)
    filed(conn, "ATLAND STAINS", *[["802000000"]] * 3, lei=SCI_LEI)
    assert not overruled(conn, ATLAND, company("802000000", "stains", "ATLAND STAINS"))


@needs_db
def test_an_lei_whose_company_has_no_number_stands(conn):
    filed(conn, "FONCIERE ATLAND", *[["598500775"]] * 3, lei=SCI_LEI)
    assert not overruled(conn, ATLAND, held="sci")


@needs_db
def test_an_lei_whose_company_one_document_names_otherwise_stands(conn):
    """PARFUMS JACQUES BOGART: one document prints another Bogart company's
    SIREN on page 31."""
    filed(conn, "PARFUMS JACQUES BOGART", ["304396047"], lei=SCI_LEI, page=31)
    assert not overruled(conn, company("304396047", "bogart", "PARFUMS JACQUES BOGART"))


@needs_db
def test_a_number_is_printed_whatever_its_spelling_or_country(conn):
    """AKKA TECHNOLOGIES prints its Belgian number with dots; the graph holds
    CACIB's SIREN under the country of its London branch."""
    filed(conn, "FONCIERE ATLAND", *[["598500775"]] * 3, lei=SCI_LEI)
    filed(conn, "ATLAND", ["0799.090.204"], lei=SCI_LEI, country="BEL")
    assert not overruled(conn, ATLAND)
    held = issuers.company_of({"gmr_id": "cacib", "registered_as": "304187701", "country": "GBR",
                         "company_lei": None})
    printed = issuers.Documents(printed={"CACIB": frozenset({("register", "304187701")})})
    assert printed.prints("CACIB", held)
