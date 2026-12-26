"""What is told of a company, and what is told again."""
from src.etl import gmr_id
from src.inpi_rne import graph
from src.inpi_rne.graph import DATASET, Known, tell
from src.inpi_rne.record import parse
from tests.inpi_rne.samples import ALPHA, BETA, GAMMA, company, person, record

GID = gmr_id.from_national_id("FRA", ALPHA)
BETA_ID = gmr_id.from_national_id("FRA", BETA)
GAMMA_ID = gmr_id.from_national_id("FRA", GAMMA)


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


def test_no_stake_is_given_a_percentage():
    """The register gives none. 7,765 read into it had to be taken back."""
    events, _ = _tell(company(BETA, "HOLDING BETA", single=True),
                      company(GAMMA, "ASSOCIEE", role="75"))
    assert ("owns", "Company") in _edges(events)  # the partner
    assert "pct_capital" not in str(events)
    assert [p["src_iri"] for k, _, _, p in events if k == "UpsertRelationship"
            and p["predicate"] == "owns"] == [f"{graph.IRI}Company/{GAMMA_ID}"]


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
    assert "DISCRETE" not in str(events)
    assert GAMMA not in str(events)


def test_a_stake_another_source_states_is_left_to_it():
    known = Known(owned={(BETA_ID, GID)})
    assert ("owns", "Company") not in _edges(_tell(company(BETA, "B", role="75"), known=known)[0])


def test_facts_fill_gaps_and_overwrite_nothing():
    known = Known(facts={GID: {"city": "LYON CEDEX", "activity_code": "64.20Z"}})
    (fact,) = [p for k, _, _, p in _tell(known=known)[0] if k == "UpsertCompany"]
    assert fact == {"gmr_id": GID, "country": "FRA", "postal_code": "69003",
                    "entity_creation_date": "1998-06-30",
                    "share_capital": 50000.0, "share_capital_currency": "EUR"}


def _facts(events):
    return next((p for k, _, _, p in events if k == "UpsertCompany" and p["gmr_id"] == GID), {})


def test_the_same_record_again_sends_nothing():
    _, result = _tell(person("MARTIN", "JEAN"), company(BETA, "B"))
    full = Known(facts={GID: parse(record(ALPHA)).facts})
    events, again = _tell(person("MARTIN", "JEAN"), company(BETA, "B"), known=full, before=result)
    assert events == []
    assert again == result


def test_only_a_company_known_by_its_number_is_named():
    raw = record(ALPHA)
    identity = raw["formality"]["content"]["personneMorale"]["identite"]
    identity["entreprise"]["denomination"] = "ALPHA SA"

    def named(have):
        events, _ = tell(parse(raw), GID, Known(facts={GID: have}), "s", None)
        return _facts(events).get("name")

    assert named({"name": f"SIREN {ALPHA}"}) == named({"name": None}) == "ALPHA SA"
    assert named({"name": "Alpha"}) is None


def test_a_filler_date_is_no_date():
    """GLEIF says 1 January 1900 of 5,104 French companies."""
    known = Known(facts={GID: {"entity_creation_date": "1900-01-01T00:00:00.000+01:00"}})
    assert _facts(_tell(known=known)[0])["entity_creation_date"] == "1998-06-30"
    real = Known(facts={GID: {"entity_creation_date": "1997-01-02T00:00:00.000+01:00"}})
    assert "entity_creation_date" not in _facts(_tell(known=real)[0])


def test_what_we_said_is_corrected_and_what_others_said_is_not():
    have = {"city": "PARIS", "share_capital": 10.0, "share_capital_currency": "EUR"}
    before = {"edges": {}, "facts": {"share_capital": 10.0, "share_capital_currency": "EUR"}}
    facts = _facts(_tell(known=Known(facts={GID: have}), before=before)[0])
    assert facts["share_capital"] == 50000.0
    assert "city" not in facts


def test_the_first_loads_creation_dates_are_corrected():
    """It kept no note of its facts, and took the day of registration."""
    have = {"entity_creation_date": "2001-02-03"}
    for before in (None, {"edges": {}}):  # a company without officers left no result
        events, result = _tell(known=Known(facts={GID: have}), before=before)
        assert _facts(events)["entity_creation_date"] == "1998-06-30"
        assert result["facts"]["entity_creation_date"] == "1998-06-30"


def test_a_strike_off_the_register_no_longer_states_is_withdrawn():
    have = {**parse(record(ALPHA)).facts, "struck_off_date": "2026-02-25"}
    events, result = _tell(known=Known(facts={GID: have}), before={"edges": {}})
    assert _facts(events) == {"gmr_id": GID, "country": "FRA", "struck_off_date": None}
    assert "struck_off_date" not in result["facts"]


def test_someone_who_left_is_marked_and_someone_gone_is_taken_back():
    _, before = _tell(person("MARTIN", "JEAN"), person("ROUX", "ANNE", role="75"))
    events, result = _tell(person("MARTIN", "JEAN", active=False), before=before)
    assert _edges(events)[("directs", "Person")]["current"] is False
    (gone,) = [p for k, _, _, p in events if k == "RetractRelationship"]
    assert gone["predicate"] == "owns"
    assert "/Person/" in gone["src_iri"]
    assert gone["source_dataset"] == DATASET
    assert gone["dst_iri"].endswith(GID)
    assert len(result["edges"]) == 1
    (person_gone,) = [iri for k, iri, _, _ in events if k == "RetractMintedEntity"]
    assert person_gone == gone["src_iri"]


def test_someone_still_named_in_another_role_is_not_taken_back():
    _, before = _tell(person("MARTIN", "JEAN", role="30", second="75"))
    assert {iri.split("/")[-1][37:-37] for iri in before["edges"]} == {"directs", "owns"}
    events, _ = _tell(person("MARTIN", "JEAN", role="30"), before=before)
    assert _kinds(events).count("RetractRelationship") == 1
    assert "RetractMintedEntity" not in _kinds(events)


def test_an_id_cannot_be_worked_back_without_the_secret():
    martin = parse(record(ALPHA, person("MARTIN", "JEAN"))).officers[0].person
    assert graph.person_id(martin, "a") == "1b8da5c2-f4a2-5277-a32c-999e2456ccd5"  # every time
    assert graph.person_id(martin, "a") != graph.person_id(martin, "b")
    events, result = _tell(person("MARTIN", "JEAN"))
    assert "1960" not in str(events)
    assert "1960" not in str(result)


def test_every_event_is_one_the_log_accepts():
    from fontem_event_schemas import validate  # pylint: disable=import-outside-toplevel
    before = _tell(person("ROUX", "ANNE", role="29"))[1]
    had = {"share_capital": 9.0, "share_capital_currency": "EUR", "struck_off_date": "2020-01-01"}
    events, _ = _tell(person("DURAND", "MARIE", usage="LE GOFF"), company(BETA, "B", role="75"),
                      before={**before, "facts": had}, known=Known(facts={GID: had}))
    assert any(p.get("struck_off_date", "") is None for _, _, _, p in events)
    assert set(_kinds(events)) == {"UpsertCompany", "UpsertPerson", "UpsertRelationship",
                                   "RetractRelationship", "RetractMintedEntity"}
    for kind, _, _, payload in events:
        validate(kind, 1, payload)
