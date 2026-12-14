"""The reader's region, at every level and in every NUTS version."""
from __future__ import annotations

from src.search.scoring import Near

#: NUTS country codes -> the alpha-3 the records carry (EL is Greece, UK the
#: United Kingdom until it left NUTS).
_ISO3 = {
    "AT": "AUT", "BE": "BEL", "BG": "BGR", "CY": "CYP", "CZ": "CZE", "DE": "DEU",
    "DK": "DNK", "EE": "EST", "EL": "GRC", "ES": "ESP", "FI": "FIN", "FR": "FRA",
    "HR": "HRV", "HU": "HUN", "IE": "IRL", "IT": "ITA", "LT": "LTU", "LU": "LUX",
    "LV": "LVA", "MT": "MLT", "NL": "NLD", "PL": "POL", "PT": "PRT", "RO": "ROU",
    "SE": "SWE", "SI": "SVN", "SK": "SVK", "AL": "ALB", "CH": "CHE", "IS": "ISL",
    "LI": "LIE", "ME": "MNE", "MK": "MKD", "NO": "NOR", "RS": "SRB", "TR": "TUR",
    "UK": "GBR", "XK": "XKX",
}


def near_region(code: str | None) -> Near | None:
    """``code``, a NUTS code of any level, as the scorer takes it."""
    if not code:
        return None
    # Imported here: the router's import stays free of the boundary files
    # until a search actually asks for a region.
    from src.data.nuts_locate import nearby  # pylint: disable=import-outside-toplevel
    region = nearby(code)
    return Near(level3=frozenset(region.level3), level2=frozenset(region.level2),
                level1=frozenset(region.level1), country=_ISO3.get(region.country))
