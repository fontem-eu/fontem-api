"""Country codes between the stats store and the sources that use alpha-3.

The store keys a country by its NUTS-0 code: Eurostat's two letters, so
Greece is EL. The graph keys it by alpha-3 on :Country, and links the two
with ``(:Country)-[:HAS_NUTS_REGION]->(:Nuts {code})``. A country row in
the store therefore reaches the graph only when its code is one of these.

``NUTS0_ALPHA3`` holds the NUTS-0 codes of the 2024 classification (the
EU-27, EFTA and the candidate countries; no United Kingdom), each with
the alpha-3 code the graph gives that country. Sources that publish
alpha-3 (the OECD, the EU Tax Observatory) keep only these countries.
"""
from __future__ import annotations

EU27 = ("AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "EL", "ES", "FI",
        "FR", "HR", "HU", "IE", "IT", "LT", "LU", "LV", "MT", "NL", "PL",
        "PT", "RO", "SE", "SI", "SK")

NUTS0_ALPHA3: dict[str, str] = {
    "AL": "ALB", "AT": "AUT", "BA": "BIH", "BE": "BEL", "BG": "BGR",
    "CH": "CHE", "CY": "CYP", "CZ": "CZE", "DE": "DEU", "DK": "DNK",
    "EE": "EST", "EL": "GRC", "ES": "ESP", "FI": "FIN", "FR": "FRA",
    "HR": "HRV", "HU": "HUN", "IE": "IRL", "IS": "ISL", "IT": "ITA",
    "LI": "LIE", "LT": "LTU", "LU": "LUX", "LV": "LVA", "ME": "MNE",
    "MK": "MKD", "MT": "MLT", "NL": "NLD", "NO": "NOR", "PL": "POL",
    "PT": "PRT", "RO": "ROU", "RS": "SRB", "SE": "SWE", "SI": "SVN",
    "SK": "SVK", "TR": "TUR", "XK": "XKX",
}

_TO_STORE = {a3: code for code, a3 in NUTS0_ALPHA3.items()}
# Kosovo has no ISO code: the EU Tax Observatory writes XKX in one file
# and KOS in another.
_TO_STORE["KOS"] = "XK"


def store_code(alpha3: str) -> str | None:
    """``GRC`` → ``EL``; None for a country outside NUTS-0."""
    return _TO_STORE.get(alpha3.strip().upper())
