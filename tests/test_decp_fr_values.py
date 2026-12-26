"""Reading DECP's typed-in values."""

import datetime as dt

import pytest

from src.etl import decp_fr_values as v

TODAY = dt.date(2026, 12, 12)


@pytest.mark.parametrize("raw,siren", [
    ("32933888300031", "329338883"), ("329 338 883", "329338883"),
    ("FR70329338883", "329338883"), ("FR77757176100", None), ("35600000000048", "356000000"),
    ("5722013600014", None), ("32933888400031", None), ("00001", None),
    ("Donnée protégée", None), (None, None), ("00000000000000", None)])
def test_a_siren_is_read_from_a_siret_a_siren_or_a_french_vat(raw, siren):
    assert v.siren_of(raw) == siren


@pytest.mark.parametrize("raw", [
    "3293388838121Z", "32933888381B74", "32933888332933888300031"])
def test_a_siren_is_read_where_something_else_follows_it(raw):
    """Its activity code in place of the SIRET's last digits, or the SIRET."""
    assert v.siren_of(raw) == "329338883"


@pytest.mark.parametrize("raw", ["3293388848121Z", "32933888339876221100031", "329338883ABCDEFGH"])
def test_but_not_where_the_check_fails_or_the_rest_is_anything(raw):
    assert v.siren_of(raw) is None


@pytest.mark.parametrize("raw,why", [
    ("Donnée protégée", "fr.supplier_protected"), ("00001", "fr.supplier_filler_number"),
    ("999999999", "fr.supplier_filler_number"), ("00000000000000", "fr.supplier_filler_number"),
    (None, None), ("12345678Z", None), ("EIFFAGEGAUTHIEMTPS", None)])
def test_an_id_that_names_nobody_says_why_and_a_strange_number_is_not_passed_on(raw, why):
    assert v.unnamed_supplier(raw) == why


def test_a_siret_that_lost_its_leading_zero():
    assert v.siren_of("5720204600012") == v.siren_of("05720204600012") == "057202046"


def test_only_a_foreign_vat_names_a_foreign_company():
    assert v.foreign_vat("ESB62652854") == "ESB62652854"
    assert v.foreign_vat("FR77757176100") is None
    assert v.foreign_vat("00001") is None


def test_dates_outside_the_register_are_not_dates():
    assert v.day(dt.date(2024, 3, 1), TODAY) == "2024-03-01"
    assert v.day(dt.datetime(2024, 3, 1, 12), TODAY) == "2024-03-01"
    assert v.day(dt.date(24, 3, 1), TODAY) is None
    assert v.day(dt.date(2027, 1, 1), TODAY) is None
    assert v.day("2024", TODAY) is None


def test_shares_counts_and_durations():
    assert v.share(0.05) == 0.05
    assert v.share(30) == 0.3
    assert v.share(713.93) is None
    assert v.share(float("nan")) is None
    assert v.share(-0.1) is None
    assert v.tenders(3) == 3
    assert v.tenders(0) is None
    assert v.tenders(999) is None
    # EDF's feed says 99 on every contract; elsewhere 99 is a count.
    assert v.tenders(99, ["edf"]) is None
    assert v.tenders(4, ["edf"]) == 4
    assert v.tenders(99, ["megalis_bretagne"]) == 99
    assert v.months(48) == 48
    assert v.months(32000) is None
    assert v.number(True) is None


@pytest.mark.parametrize("amount,placeholder", [
    (99999999.99, True), (999999999, True), (12311111111.0, True), (99999999999.0, True),
    (399999996.0, True), (3999999996.0, True), (12000000000.0, False), (1_200_000.0, False),
    (9999999.0, False), (150000000.0, False), (221457302.15, False)])
def test_amounts_typed_to_fill_the_field(amount, placeholder):
    assert v.is_placeholder(amount) is placeholder


def test_clauses_drop_what_says_nothing():
    assert v.clause("Pas de considération environnementale, Clause environnementale") \
        == "Clause environnementale"
    assert v.clause("Sans objet") is None
    assert v.clause(None) is None
    assert v.has_clause("Sans objet") is False
    assert v.has_clause(None) is None
    assert v.has_clause("Critère environnemental") is True


def test_procedures_and_natures():
    assert v.procedure_type("Appel d’offres ouvert") == "open"
    assert v.procedure_type("Appel d offres restreint") == "restricted"
    assert v.procedure_type("Marché passé sans publicité ni mise en concurrence préalable") \
        == "neg-wo-call"
    assert v.procedure_type("Procédure concurrentielle avec négociation") == "neg-w-call"
    assert v.procedure_type("Procédure négociée avec mise en concurrence préalable") \
        == "neg-w-call"
    assert v.procedure_type("Dialogue compétitif") == "comp-dial"
    assert v.procedure_type("Procédure adaptée") is None
    assert v.nature("MARCHE SUBSEQUENT") == "Marché subséquent"
    assert v.nature("Concession de service") == "Concession de service"
    assert v.nature(None) is None
    assert v.is_framework("ACCORD-CADRE", None)
    assert v.is_framework("Marché", "Accord-cadre")
    assert not v.is_framework("Marché subséquent", "Sans objet")


@pytest.mark.parametrize("code,kind,nuts", [
    ("75012", "Code postal", "FR101"), ("01000", "Code postal", "FRK21"),
    ("1000", "Code postal", "FRK21"), ("20000", "Code postal", "FRM01"),
    ("20200", "CODE POSTAL", "FRM02"), ("2A004", "Code commune", "FRM01"),
    ("97420", "Code postal", "FRY40"), ("6", "Code département", "FRL03"),
    ("11", "Code région", "FR1"), ("84", "CODE REGION", "FRK"), ("FR", "Code pays", "FR"),
    ("85800", "Code pays", "FRG05"), ("NIMES", None, None), ("142", "Code canton", None),
    ("99100", "Code postal", None)])
def test_places(code, kind, nuts):
    assert v.place_nuts(code, kind) == nuts


def test_text_is_one_line():
    assert v.text(" Travaux&nbsp;de \n voirie ") == "Travaux de voirie"
    assert v.text("") is None
    assert v.fold("Réfection d’une école") == "refection d une ecole"
