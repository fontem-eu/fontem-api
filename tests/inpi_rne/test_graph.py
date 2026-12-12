"""What is told of a company, and what is told again."""
from src.etl import gmr_id
from src.inpi_rne import graph
from src.inpi_rne.graph import DATASET, Known, tell
from src.inpi_rne.record import parse
from tests.inpi_rne.samples import ALPHA, BETA, GAMMA, company, person, record

GID = gmr_id.from_national_id("FRA", ALPHA)
BETA_ID = gmr_id.from_national_id("FRA", BETA)


def _tell(*powers, known=None, before=None, secret="s", **more):
    return tell(parse(record(ALPHA, *powers, **more)), GID, known or Known(), secret, before)


def _edges(events):
    return {(p["predicate"], p["src_iri"].split("/")[-2]): p["properties"]
            for kind, _, _, p in events if kind == "UpsertRelationship"}


def _kinds(events):
    return [kind for kind, *_ in events]


def test_a_manager_and_partner_is_one_person_with_two_edges():
    events, _ = _tell(person("MARTIN", "JEAN", role="29"))
    assert _edges(events) == {
        ("directs", "Person"): {"source_dataset": DATASET, "current": True,
                                "role": "Gérant et associé indéfiniment responsable"},
        ("owns", "Person"): {"source_dataset": DATASET, "current": True,
                             "role": "Gérant et associé indéfiniment responsable"}}
    assert _kinds(events).count("UpsertPerson") == 1


def test_several_roles_are_one_edge():
    events, _ = _tell(person("MARTIN", "JEAN", role="51"), person("MARTIN", "JEAN", role="53"),
                      person("MARTIN", "JEAN", role="65", active=False))
    assert _edges(events)[("directs", "Person")]["role"] == (
        "Président du conseil d’administration; Directeur Général")  # not the one that ended


def test_an_unspecified_role_is_said_to_be_one_unless_another_is_known():
    role = ("directs", "Person")
    alone, _ = _tell(person("ROUX", "ANNE", role="99"))
    assert _edges(alone)[role]["role"] == "Dirigeant (fonction non précisée au registre)"
    both, _ = _tell(person("ROUX", "ANNE", role="99"), person("ROUX", "ANNE", role="65"))
    assert _edges(both)[role]["role"] == "Administrateur"


def test_a_company_that_is_sole_shareholder_owns_it_all():
    events, _ = _tell(company(BETA, "HOLDING BETA", sole=True))
    assert _edges(events)[("owns", "Company")]["pct_capital"] == 100.0
    assert ("directorOf", "Company") in _edges(events)


def test_an_officers_company_enters_once_and_only_if_the_graph_lacks_it():
    minted = [p for k, _, _, p in _tell(company(BETA, "HOLDING BETA"))[0]
              if k == "UpsertCompany" and p["gmr_id"] == BETA_ID]
    assert minted == [{"gmr_id": BETA_ID, "name": "HOLDING BETA", "country": "FRA",
                       "registered_as": BETA}]
    known = Known(companies={BETA: "11111111-1111-5111-8111-111111111111"})
    events, _ = _tell(company(BETA, "HOLDING BETA"), known=known)
    assert not [p for k, _, _, p in events if k == "UpsertCompany" and p["gmr_id"] != GID]
    assert any("11111111-1111" in iri for k, iri, _, _ in events if k == "UpsertRelationship")


def test_a_company_that_may_not_be_republished_is_not_named_as_an_officer():
    events, result = _tell(company(GAMMA, "DISCRETE"), known=Known(hidden=frozenset({GAMMA})))
    assert not result["edges"]
    assert "DISCRETE" not in str(events) and GAMMA not in str(events)


def test_a_stake_another_source_states_is_left_to_it():
    known = Known(owned={(BETA_ID, GID)})
    assert ("owns", "Company") not in _edges(_tell(company(BETA, "B", sole=True), known=known)[0])


def test_facts_fill_gaps_and_overwrite_nothing():
    known = Known(facts={GID: {"city": "LYON CEDEX", "share_capital": 1.0}})
    (fact,) = [p for k, _, _, p in _tell(known=known)[0] if k == "UpsertCompany"]
    assert fact == {"gmr_id": GID, "country": "FRA", "postal_code": "69003",
                    "activity_code": "70.22Z", "entity_creation_date": "2001-02-03"}


def test_the_same_record_again_sends_no_edge():
    _, result = _tell(person("MARTIN", "JEAN"), company(BETA, "B"))
    full = Known(facts={GID: parse(record(ALPHA)).facts})
    events, again = _tell(person("MARTIN", "JEAN"), company(BETA, "B"), known=full, before=result)
    assert events == [] and again == result


def test_someone_who_left_is_marked_and_someone_gone_is_taken_back():
    _, before = _tell(person("MARTIN", "JEAN"), person("ROUX", "ANNE", role="75"))
    events, result = _tell(person("MARTIN", "JEAN", active=False), before=before)
    assert _edges(events)[("directs", "Person")]["current"] is False
    (gone,) = [p for k, _, _, p in events if k == "RetractRelationship"]
    assert gone["predicate"] == "owns" and "/Person/" in gone["src_iri"]
    assert gone["source_dataset"] == DATASET and gone["dst_iri"].endswith(GID)
    assert len(result["edges"]) == 1


def test_an_id_cannot_be_worked_back_without_the_secret():
    martin = parse(record(ALPHA, person("MARTIN", "JEAN"))).officers[0].person
    assert graph.person_id(martin, "a") == graph.person_id(martin, "a")
    assert graph.person_id(martin, "a") != graph.person_id(martin, "b")
    events, result = _tell(person("MARTIN", "JEAN"))
    assert "1960" not in str(events) and "1960" not in str(result)


def test_every_event_is_one_the_log_accepts():
    from fontem_event_schemas import validate  # pylint: disable=import-outside-toplevel
    before = _tell(person("ROUX", "ANNE", role="29"))[1]
    events, _ = _tell(person("DURAND", "MARIE", usage="LE GOFF"), company(BETA, "B", sole=True),
                      before=before)
    assert {"UpsertCompany", "UpsertPerson", "UpsertRelationship",
            "RetractRelationship"} == set(_kinds(events))
    for kind, _, _, payload in events:
        validate(kind, 1, payload)
