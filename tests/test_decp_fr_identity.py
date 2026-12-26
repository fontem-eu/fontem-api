"""Which DECP records are one contract: the cases are the published file's."""

import pytest

from src.etl.decp_fr_identity import chains, merge
from tests.decp_fr_rows import COLAS, EIFFAGE, SOPREMA, holder, version

AWS, SCRAP = "aws_marches-publics.info", "scrap_marches-publics.info"


def _groups(*versions) -> list[set[str]]:
    return sorted(({c.number for c in g} for g in merge(chains(list(versions)))), key=sorted)


def test_a_modification_stays_with_its_contract():
    found = chains([version(), version(day="2024-09-01", number=1, montant=120_000.0)])
    assert len(found) == 1
    assert len(found[0].versions) == 2


def test_a_cut_id_shared_by_other_holders_is_other_contracts():
    one = version("202", sourceDataset=AWS)
    other = version("202", "2024-06-01", [holder(SOPREMA)], number=1, sourceDataset=AWS)
    found = chains([one, other])
    assert [c.key.rsplit("@", 1)[-1] for c in found[1:]] == ["2024-06-01"]
    assert found[0].key == one.uid


def test_a_transfer_in_a_feed_with_sound_ids_is_one_contract():
    found = chains([version(), version(day="2024-06-01", holders=[holder(SOPREMA)], number=1)])
    assert len(found) == 1
    renamed = version(day="2024-06-01", holders=[holder(SOPREMA)], number=1, objet="Autre objet")
    assert len(chains([version(), renamed])) == 2


def test_the_copies_a_modification_number_makes_are_one():
    assert _groups(version("2021238510000"), version("2021238510001"),
                   version("2021238510004")) == [{"2021238510000", "2021238510001",
                                                  "2021238510004"}]


def test_two_lots_of_one_day_and_ceiling_stay_two():
    lots = [version(f"2023AC05{n}", montant=480_000.0, objet=f"Travaux d'assainissement - Lot 1{n}")
            for n in (0, 1)]
    assert len(_groups(*lots)) == 2


def test_the_same_contract_in_three_feeds_is_one():
    assert _groups(
        version("2025S250", sourceDataset=AWS), version("2025S25041", sourceDataset=SCRAP),
        version("20250041", objet="LOT 1 VOIRIE")) == [{"2025S250", "2025S25041", "20250041"}]


def test_lots_one_feed_lists_apart_stay_apart_whatever_another_calls_them():
    lots = [version(f"24A0{n}", objet=f"Lot {n} : voirie", montant=50_000.0) for n in (1, 2)]
    titled = [version(f"P24A0{n}", objet=f"Réfection - Lot {n} : voirie", montant=50_000.0,
                      sourceDataset="megalis_bretagne") for n in (1, 2)]
    assert _groups(*lots, *titled) == [{"24A01", "P24A01"}, {"24A02", "P24A02"}]


def test_a_copy_without_holder_needs_the_title():
    bare = version("2024M0", holders=[], sourceDataset=SCRAP)
    assert len(_groups(version(), bare)) == 1
    other = version("2024M0", holders=[], sourceDataset=SCRAP, objet="Fourniture de gaz médicaux")
    assert len(_groups(version(), other)) == 2


def test_a_round_price_alone_ties_nothing():
    a = version("24FUTE1", objet="Lot 1 pain", montant=90_000.0, codeCPV="15810000")
    b = version("XK902", objet="Outillage de menuiserie", montant=90_000.0, codeCPV="44510000",
                sourceDataset="arnia")
    assert len(_groups(a, b)) == 2


def test_a_copy_in_one_feed_under_another_id():
    exact = {"montant": 179_240.56, "sourceDataset": "arnia"}
    assert len(_groups(version("2024T00120", **exact), version("X1J2024T0012001", **exact))) == 1
    elsewhere = version("X1J2024T0012001", **exact, lieuExecution_code="58000")
    assert len(_groups(version("2024T00120", **exact), elsewhere)) == 2


@pytest.mark.parametrize("over,merged", [
    ({"day": None}, True),                                    # one feed has no date
    ({"montant": 120_000.0}, True),                           # a price after a modification
    ({"day": "2024-03-20", "montant": 120_000.0}, False),     # neither agrees
    ({"day": "2025-03-01"}, False),                           # next year's
    ({"objet": "Autre objet", "montant": 9.5e5}, False)])
def test_an_id_with_and_without_its_number(over, merged):
    other = version("2024M0120001", **{"sourceDataset": "pes_marche_legacy", **over})
    assert (len(_groups(version("2024M01200"), other)) == 1) is merged


def test_redacted_contracts_are_never_merged():
    edf = {"objet": "Donnée protégée", "montant": 0.0, "sourceDataset": "edf"}
    assert len(_groups(version("C4T2115160", **edf), version("C4T2115180", **edf))) == 2


def test_a_group_contract_is_met_by_its_leader():
    both = version(holders=[holder(COLAS), holder(EIFFAGE)])
    leader = version("2024M012", sourceDataset="megalis_bretagne")
    assert len(_groups(both, leader)) == 1
