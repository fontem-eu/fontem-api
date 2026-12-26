"""Assembling a DECP contract from its records, and what its amount is worth."""

import pytest

from src.etl import decp_fr_contracts as k
from src.etl.decp_fr_identity import chains, merge
from tests.decp_fr_rows import COLAS, EIFFAGE, SOPREMA, holder, version

LEGACY = "pes_marche_legacy"


def _one(*versions) -> k.Contract:
    groups = merge(chains(list(versions)))
    assert len(groups) == 1
    return k.assemble(groups[0])


def test_each_field_is_the_fullest_records_that_has_it():
    bare = version("2024M012", objet="LOT 1 VOIRIE", sourceDataset="megalis_bretagne",
                   procedure=None, offresRecues=4)
    contract = _one(version(), bare)
    assert contract.title == "Réfection de la chaussée - Lot 1 : voirie"
    assert contract.lot_title == "LOT 1 VOIRIE"
    assert contract.row["offresRecues"] == 4
    assert contract.row["procedure"] == "Procédure adaptée"
    assert contract.feeds == ["megalis_bretagne", "pes_marche_2024"]
    assert len(contract.uids) == 2
    assert contract.key == min(contract.uids)


def test_a_garbled_title_gives_way_to_a_clean_one():
    garbled = version("2024M012", objet="R�fection de la chauss�e de la rue - Lot 1 : voirie",
                      sourceDataset=LEGACY)
    assert "�" not in _one(version(), garbled).title


def test_the_modifications_are_those_of_the_copy_that_goes_furthest():
    contract = _one(
        version("2024M01200", sourceDataset=LEGACY),
        version("2024M01201", sourceDataset=LEGACY),
        version("2024M01201", "2024-09-01", sourceDataset=LEGACY, number=1, montant=120_000.0),
        version("2024M01201", "2025-01-01", sourceDataset=LEGACY, number=2, montant=8_000.0,
                dureeMois=14))
    assert [m.date for m in contract.modifications] == ["2024-09-01", "2025-01-01"]
    assert contract.modifications[-1].months == 14
    assert contract.amount == 100_500.0
    # 8,000 is the amendment's own amount, not the contract's new total.
    assert contract.restated == 120_000.0


def test_holders_are_companies_and_a_filler_is_kept_as_printed():
    contract = _one(version(holders=[
        holder(COLAS, None), holder(COLAS), holder(EIFFAGE, "Eiffage Route"),
        holder("ESB62652854", None, titulaire_typeIdentifiant="TVA"),
        holder("00001", None, titulaire_typeIdentifiant="HORS-UE")]))
    assert [(h.siren, h.vat) for h in contract.holders] == [
        ("329338883", None), ("398762211", None), (None, "ESB62652854")]
    assert contract.holders[0].name == "Colas France (Agence Nord)"
    assert contract.unnamed == [("00001", "fr.supplier_filler_number")]


@pytest.mark.parametrize("over,flag,counted", [
    ({}, None, True),
    ({"montant": None}, "no_awarded_value", False),
    ({"montant": 1.0}, "zero_value", False),
    ({"montant": -500.0}, "concession_negative", False),
    ({"montant": 999999999.0}, "implausible_magnitude", False),
    ({"montant": 3e7, "montant_anomalie": "aberrant"}, "implausible_magnitude", False),
    ({"montant": 3e7, "montant_anomalie": "suspect"}, "implausible_magnitude", False),
    ({"montant": 4e9}, "implausible_magnitude", False)])
def test_what_an_amount_is_worth(over, flag, counted):
    marks = k.value_marks(_one(version(**over)))
    assert marks.get("value_quality_flag") == flag
    assert ("value_eur" in marks and not marks.get("value_low_confidence")) is counted
    assert marks.get("value_quarantined", False) is (
        flag not in (None, "no_awarded_value") and "value_eur" not in marks)


def _all(*versions) -> list[k.Contract]:
    contracts = sorted((k.assemble(g) for g in merge(chains(list(versions)))),
                       key=lambda c: c.key)
    k.procedures(contracts)
    return contracts


def test_the_lots_of_a_procedure_share_its_name():
    lots = _all(version("A1", objet="Rénovation du collège Volney - Lot 1 : gros œuvre"),
                version("A2", "2024-04-02", [holder(SOPREMA)], montant=80_000.0,
                        objet="Rénovation du collège Volney - Lot 2 : couverture"),
                version("B1", "2024-03-05", objet="Entretien des espaces verts de la ville"),
                version("C1", "2025-03-01", objet="Rénovation du collège Volney - Lot 3 : VRD"))
    assert lots[0].procedure == lots[1].procedure == lots[0].key
    assert lots[2].procedure == lots[2].key
    assert lots[3].procedure == lots[3].key


def test_a_lot_named_by_its_number_alone_ties_nothing():
    assert not k.title_roots("LOT 7 TOITURE TERRASSE ET ETANCHEITE")
    assert not k.title_roots(None)


def test_a_frameworks_one_ceiling_is_counted_once():
    common = {"objet": "Prestations de télésurveillance des bâtiments", "montant": 2e6,
              "techniques": "Accord-cadre"}
    found = _all(version("F1", **common), version("F2", holders=[holder(SOPREMA)], **common),
                 version("F3", holders=[holder(EIFFAGE)], **{**common, "montant": 3e6}))
    marks = [k.value_marks(c) for c in found]
    assert [m.get("value_quality_flag") for m in marks] == [None, "repeated_ceiling", None]
    assert marks[1]["value_low_confidence"] is True
    assert marks[1]["value_eur"] == 2e6
