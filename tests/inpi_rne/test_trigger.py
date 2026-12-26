"""From a company's number to its officers."""
# pylint: disable=redefined-outer-name
import pytest

from src.etl import gmr_id
from src.inpi_rne.stock import Stock
from src.inpi_rne.trigger import InpiRegister, siren_of, valid_siren
from src.triggers.model import Task
from tests.inpi_rne.samples import (
    ALPHA, BETA, DELTA, GAMMA, TRADER, company, person, record, write_stock,
)

ID = {s: gmr_id.from_national_id("FRA", s) for s in (ALPHA, BETA, GAMMA, DELTA, TRADER)}


class Reader:
    """The graph: which companies exist, and who has a DECP contract."""

    def __init__(self, with_decp=()):
        self.with_decp, self.asked = with_decp, []

    def facts(self, ids):
        return [{"id": i, "facts": {}, "decp": i in self.with_decp, "owners": []} for i in ids]

    def companies(self, sirens):
        self.asked.append(sirens)
        return {}

    def french_companies(self):
        return [{"gmr_id": "by-number", "vat": None, "registered_as": ALPHA, "lei": None},
                {"gmr_id": "by-lei", "vat": "FR40" + ALPHA, "registered_as": ALPHA, "lei": "L"},
                {"gmr_id": "typo", "vat": None, "registered_as": "123456789", "lei": None}]


@pytest.fixture
def register(tmp_path):
    write_stock(tmp_path, [record(ALPHA, person("MARTIN", "JEAN"), company(GAMMA, "DISCRETE")),
                           record(BETA, person("MARTIN", "JEAN"))],
                [record(GAMMA, hidden=True), record(TRADER, kind="personnePhysique")])
    made = InpiRegister(Stock.newest(tmp_path), Reader())
    made.secret = "s"
    return made


def _run(register, *sirens, results=None):
    steps = list(register.run([Task(s, {"gmr_id": ID[s]}, (results or {}).get(s)) for s in sirens]))
    return ([e for s in steps for e in s.events],
            {d.key: d.outcome for s in steps for d in s.ended},
            {d.key: d.result for s in steps for d in s.ended})


def test_how_each_kind_of_task_ends(register):
    events, outcomes, _ = _run(register, ALPHA, BETA, GAMMA, DELTA, TRADER)
    assert outcomes == {ALPHA: "loaded", BETA: "loaded", GAMMA: "withheld", DELTA: "absent",
                        TRADER: "sole trader"}
    assert "DISCRETE" not in str(events)
    assert ID[GAMMA] not in str(events)
    assert ID[TRADER] not in str(events)


def test_one_person_at_two_companies_is_one_person(register):
    events, _, _ = _run(register, ALPHA, BETA)
    people = {iri for kind, iri, _, _ in events if kind == "UpsertPerson"}
    directs = [p for kind, _, _, p in events if kind == "UpsertRelationship"]
    assert len(people) == 1
    assert len(directs) == 2
    assert {p["dst_iri"].rsplit("/")[-1] for p in directs} == {ID[ALPHA], ID[BETA]}


def test_a_sole_trader_with_a_public_contract_gets_facts_and_no_people(register):
    register.reader.with_decp = {ID[TRADER]}
    events, outcomes, _ = _run(register, TRADER)
    assert outcomes == {TRADER: "loaded"}
    assert [kind for kind, *_ in events] == ["UpsertCompany"]


def test_a_company_hidden_since_is_taken_back(tmp_path, register):
    _, _, results = _run(register, ALPHA)
    write_stock(tmp_path, [record(ALPHA, hidden=True)], edition="20260901_0900")
    later = InpiRegister(Stock.newest(tmp_path), Reader())
    later.secret = "s"
    assert later.version() != register.version()
    events, outcomes, _ = _run(later, ALPHA, results=results)
    assert outcomes == {ALPHA: "withheld"}
    assert [kind for kind, *_ in events] == ["RetractRelationship", "RetractMintedEntity"]


def test_seeding_gives_each_number_one_company_the_one_with_a_lei(register):
    (subject,) = register.seed()
    assert (subject.key, subject.data) == (ALPHA, {"gmr_id": "by-lei"})


@pytest.mark.parametrize("payload, siren", [
    ({"vat": "FR 40 100 000 009"}, ALPHA),
    ({"country": "FRA", "registered_as": ALPHA}, ALPHA),
    ({"country": "FRA", "registered_as": ALPHA + "00012"}, ALPHA),
    ({"country": "DEU", "registered_as": ALPHA}, None),
    ({"country": "FRA", "registered_as": "100000008"}, None),
    ({"country": "FRA", "name": "Sans numéro"}, None)])
def test_which_companies_have_a_siren(payload, siren):
    assert siren_of(payload) == siren


def test_check_digits():
    assert valid_siren("552081317")
    assert valid_siren("775670417")
    assert not valid_siren("552081318")
    assert not valid_siren("000000000")
