"""What is kept of a record, and what is not."""
import pytest

from src.inpi_rne.record import name_case, newest, parse
from tests.inpi_rne.samples import ALPHA, BETA, company, person, record


def _officers(*powers):
    return parse(record(ALPHA, *powers)).officers


def test_a_companys_facts():
    facts = parse(record(ALPHA, detailCessationEntreprise={"dateRadiation": "2024-05-31"})).facts
    assert facts == {
        "activity_code": "70.22Z", "entity_creation_date": "1998-06-30",
        "struck_off_date": "2024-05-31", "city": "Lyon", "postal_code": "69003",
        "share_capital": 50000.0, "share_capital_currency": "EUR"}


@pytest.mark.parametrize("amount, currency, kept", [
    (7622.45, "Francs français", "FRF"), (7622.45, "FRF", "FRF"), (10.0, "EUR", "EUR"),
    (0, "EUR", None), (10.0, "", None), (10.0, "divers", None), ("beaucoup", "EUR", None)])
def test_a_capital_needs_an_amount_and_a_currency(amount, currency, kept):
    said = {"description": {"montantCapital": amount, "deviseCapital": currency}}
    assert parse(record(ALPHA, identite=said)).facts.get("share_capital_currency") == kept


def test_a_company_is_created_when_it_begins_not_when_its_seat_moves():
    """dateCreation and dateImmat start anew at each court's register."""
    def created(**dates):
        facts = parse(record(ALPHA, identite={"entreprise": dates})).facts
        return facts.get("entity_creation_date")
    assert created(dateDebutActiv="1979-11-02", dateImmat="2003-08-29") == "1979-11-02"
    assert created(dateImmat="2003-08-29") == "2003-08-29"
    assert created(dateDebutActiv="1900-01-01", dateImmat="2003-08-29") == "2003-08-29"
    assert created(dateImmat="2999-01-01") is None


def test_a_registration_kept_open_is_not_a_strike_off():
    ended = {"dateRadiation": "2026-02-25", "indicateurMaintienImmatriculationRegistre": True}
    kept = parse(record(ALPHA, person("ROUX", "ANNE"), detailCessationEntreprise=ended))
    assert "struck_off_date" not in kept.facts
    assert kept.officers[0].current


def test_nobody_is_in_office_at_a_company_struck_off():
    ended = {"dateRadiation": "2018-08-03"}
    gone = parse(record(ALPHA, person("ROUX", "ANNE"), detailCessationEntreprise=ended))
    assert [o.current for o in gone.officers] == [False]


def test_a_hidden_record_is_not_read():
    """INPI: a re-user may not republish it (diffusionINSEE = "N")."""
    found = parse(record(ALPHA, person("MARTIN", "JEAN"), hidden=True))
    assert found.hidden
    assert not found.facts
    assert not found.officers


def test_the_month_of_birth_is_only_in_the_key_and_the_key_is_not_shown():
    (officer,) = _officers(person("MARTIN", "PAUL", "JEAN", born="1960-05-17"))
    assert officer.person.name == "Paul Martin"
    assert "1960" not in repr(officer)


def _key(*args, **kw):
    return _officers(person(*args, **kw))[0].person.key


def test_who_is_the_same_person():
    martin = _key("MARTIN", "PAUL", "HENRI")
    assert martin == _key("Martin", "Paul")  # one filing gives all given names, another the first
    assert martin != _key("MARTIN", "PAUL", born="1961-05")
    assert martin != _key("MARTIN", "PAULE")


def test_without_a_month_of_birth_a_name_joins_nobody():
    here = parse(record(ALPHA, person("MARTIN", "JEAN", born=None))).officers[0].person.key
    there = parse(record(BETA, person("MARTIN", "JEAN", born=None))).officers[0].person.key
    assert here != there


def _people(*powers):
    return {o.person.key for o in _officers(*powers)}


def test_one_person_entered_twice_in_a_company_is_one():
    president = person("MARTIN", "PAUL", "HENRI", born="1960-05", role="51")
    assert len(_people(president, person("MARTIN", "PAUL", born=None, role="65"))) == 1
    assert len(_people(president, person("MARTIN", "PAUL", "HENRI", born="1960-06"))) == 1


def test_father_and_son_are_two():
    father, son = person("MARTIN", "PAUL", born="1934-05"), person("MARTIN", "PAUL", born="1960-05")
    assert len(_people(father, son)) == 2
    assert len(_people(father, son, person("MARTIN", "PAUL", born=None))) == 3  # whose is it?
    assert len(_people(person("MARTIN", "PAUL", "HENRI", born="1960-05"),
                       person("MARTIN", "PAUL", "YVES", born="1960-06"))) == 2


def test_a_married_name_is_shown_and_the_birth_name_kept_beside_it():
    (officer,) = _officers(person("DURAND", "MARIE", usage="LE GOFF"))
    assert officer.person.name == "Marie Le Goff"
    assert officer.person.birth_name == "Marie Durand"


def test_auditors_and_liquidators_are_left_out():
    assert not _officers(company(BETA, "AUDIT SA", role="71"), person("ROUX", "ANNE", role="40"))


def test_an_unspecified_role_counts_only_in_a_commercial_company():
    """LVMH's chairman is filed as "Autre" (99). In a civil company that may
    be a mere partner."""
    roux = person("ROUX", "ANNE", role="99")
    assert len(parse(record(ALPHA, roux, form="5599")).officers) == 1
    assert not parse(record(ALPHA, roux, form="6540")).officers


def test_jean_pierre_is_not_jean():
    """The register gives "JEAN", "PIERRE" for Jean-Pierre as for Jean with a
    middle name; Jean, Marie and Anne take the next name along."""
    (officer,) = _officers(person("MARTIN", "JEAN", "PIERRE", "LOUIS"))
    assert officer.person.name == "Jean Pierre Martin"
    assert officer.person.key == _key("MARTIN", "JEAN-PIERRE")
    assert officer.person.key != _key("MARTIN", "JEAN", "PAUL")
    assert _officers(person("ARNAULT", "BERNARD", "JEAN"))[0].person.name == "Bernard Arnault"


def test_a_company_without_a_number_or_naming_itself_is_left_out():
    assert not _officers(company("", "SANS NUMERO"), company(ALPHA, "ELLE-MEME"))


def test_an_officer_with_a_single_shareholder_is_not_one_itself():
    """The flag is about the officer company: INPI sets it on auditors."""
    assert not _officers(company(BETA, "AUDIT SAS", role="71", single=True))
    (president,) = _officers(company(BETA, "HOLDING BETA", role="73", single=True))
    assert president.roles == ("73",)


@pytest.mark.parametrize("surname, given, name", [
    ("GUINOT NEE LEGENDRE", ["NICOLE"], "Nicole Guinot"),
    ("MME BERTHON", ["MARCELLE"], "Marcelle Berthon"),
    ("LABAT EPOUSE ZHENDRE", ["ALINE"], "Aline Labat"),
    ("ROUSSELET NICOLAS", [], "Rousselet Nicolas"),
    ("RENEE", ["PAUL"], "Paul Renee")])
def test_what_is_typed_around_a_surname_is_not_the_name(surname, given, name):
    assert _officers(person(surname, *given))[0].person.name == name


@pytest.mark.parametrize("surname", [
    "COMITE INTERPROFESSIONNEL DU VINS DE CHAMPAGNE", "VIGOT HOLDING", "MAZARS",
    "REPRESENTANT LA VILLE DE CRETEIL: VIVES JOSETTE"])
def test_an_organisation_entered_as_a_person_is_nobody(surname):
    assert not _officers(person(surname))
    assert _officers(person("VILLE", "JEAN"))  # with a given name it is a surname


def test_the_last_updated_of_two_records_is_believed_and_hidden_wins():
    old, new = record(ALPHA), record(ALPHA, person("ROUX", "ANNE"), updated="2026-03-01")
    assert len(newest([new, old]).officers) == 1
    assert newest([new, record(ALPHA, hidden=True, updated="2020-01-01")]).hidden
    assert newest([]) is None


@pytest.mark.parametrize("raw, shown", [
    ("JEAN-PIERRE", "Jean-Pierre"), ("D'ORMESSON", "d'Ormesson"), ("ÉLODIE", "Élodie"),
    ("DONNEDIEU DE VABRES", "Donnedieu de Vabres"), ("DESMARAIS", "Desmarais"),
    ("MacGREGOR", "MacGREGOR"), (None, "")])
def test_names_in_capitals_are_written_as_names(raw, shown):
    assert name_case(raw) == shown
