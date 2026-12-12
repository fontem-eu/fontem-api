"""DECP rows for the tests: the published columns, one dict per row."""

from __future__ import annotations

import datetime as dt

from src.etl.decp_fr_records import HOLDER_COLUMNS, VERSION_COLUMNS, Version

BUYER = "21750001600019"        # Ville de Paris, a valid SIRET
COLAS, SOPREMA, EIFFAGE = "32933888300031", "48519755200238", "39876221100363"


def holder(siret: str = COLAS, name: str = "Colas France (Agence Nord)", **over) -> dict:
    row = dict.fromkeys(HOLDER_COLUMNS)
    row |= {"titulaire_id": siret, "titulaire_typeIdentifiant": "SIRET", "titulaire_nom": name,
            "titulaire_categorie": "GE", "titulaire_activite_code": "42.11Z",
            "titulaire_departement_code": "75", "titulaire_commune_nom": "Paris"}
    return row | over


def version(contract_id: str = "2024M01200", day: str | None = "2024-03-01",
            holders: list[dict] | None = None, *, number: int = 0, **over) -> Version:
    row = dict.fromkeys(VERSION_COLUMNS)
    row |= {"id": contract_id, "acheteur_id": BUYER, "acheteur_nom": "Ville de Paris",
            "objet": "Réfection de la chaussée - Lot 1 : voirie", "montant": 100_500.0,
            "codeCPV": "45233141", "nature": "Marché", "type": "Travaux",
            "procedure": "Procédure adaptée", "techniques": "Sans objet",
            "lieuExecution_code": "75012", "lieuExecution_typeCode": "Code postal",
            "acheteur_departement_code": "75", "acheteur_categorie": "Commune",
            "datePublicationDonnees": dt.date(2024, 3, 9), "sourceDataset": "pes_marche_2024"}
    row |= over
    return Version(over.get("uid") or f"{BUYER}{contract_id}_{row['codeCPV']}", number,
                   dt.date.fromisoformat(day) if day else None,
                   {k: row[k] for k in VERSION_COLUMNS}, [holder()] if holders is None else holders)
