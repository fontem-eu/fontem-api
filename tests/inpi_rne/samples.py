"""A made-up register: the shape is INPI's, the companies and people are not real."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

#: SIRENs that pass the check digit.
ALPHA, BETA, GAMMA, DELTA, TRADER = "100000009", "100000017", "100000025", "100000033", "100000041"


# pylint: disable=too-many-arguments
def person(surname, *given, born="1960-05", role="30", active=True, usage=None, second=None):
    return {"typeDePersonne": "INDIVIDU", "roleEntreprise": role, "secondRoleEntreprise": second,
            "actif": active, "individu": {"descriptionPersonne": {
                "nom": surname, "prenoms": list(given), "dateDeNaissance": born,
                "nomUsage": usage}}}


def company(siren, name, role="73", active=True, single=False):
    """``single``: that company has a single shareholder itself."""
    return {"typeDePersonne": "ENTREPRISE", "roleEntreprise": role, "actif": active,
            "entreprise": {"siren": siren, "denomination": name,
                           "indicateurAssocieUnique": single}}


def record(siren, *powers, kind="personneMorale", hidden=False, updated="2026-01-01",
           form="5710", **more):
    body = {"identite": {"entreprise": {"codeApe": "7022Z", "dateImmat": "2001-02-03",
                                        "dateDebutActiv": "1998-06-30"},
                         "description": {"montantCapital": 50000.0, "deviseCapital": "EUR"}},
            "adresseEntreprise": {"adresse": {"commune": "LYON", "codePostal": "69003"}},
            "composition": {"pouvoirs": list(powers)}}
    body.update(more)
    return {"siren": siren, "updatedAt": updated, "formality": {
        "siren": siren, "formeJuridique": form, "diffusionINSEE": "N" if hidden else "O",
        "diffusionCommerciale": True, "content": {kind: body}}}


def write_stock(root: Path, *files, edition="20260304_1400") -> Path:
    """``files``: each a list of records."""
    (root / "stock").mkdir(parents=True, exist_ok=True)
    path = root / "stock" / f"stock_RNE_formalites_NIVEAU1_{edition}.zip"
    with zipfile.ZipFile(path, "w") as out:
        for n, records in enumerate(files, 1):
            out.writestr(f"stock_{n:06d}.json", json.dumps(records))
    return path
