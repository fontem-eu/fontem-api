"""Comext's country codes in the graph's convention, by year.

Comext names countries in alpha-2 as the map stood in each year: the
Soviet Union until 1991, Czechoslovakia and later Serbia and Montenegro
under one code, and a few codes of its own. The graph uses alpha-3, with
ISO 3166-3 codes for countries that no longer exist. load_eu_trade maps
every reporter and partner through ``to_graph_code`` and back through
``to_eurostat_code`` for the API cross-check and the codelists.
"""

from __future__ import annotations

from src.services.location_service import LocationService

#: Comext's own code for a country that has an ISO one: Serbia is XS.
EUROSTAT_ISO2 = {"XS": "RS"}
#: Codes Comext used for a while before a country got its own: Montenegro
#: XM (2008, beside ME), East Timor TP (to 2002), West Bank and Gaza XP (to
#: 2001). Folded into today's country; the API answers for today's code.
RETIRED_ISO2 = {"XM": "ME", "TP": "TL", "XP": "PS"}
#: Countries that no longer exist, by their ISO 3166-3 alpha-3. CS is
#: Czechoslovakia until it split (1993) and Serbia and Montenegro from 2003,
#: so it is decided by the year (see to_graph_code).
FORMER = {"SU": "SUN", "DD": "DDR", "YU": "YUG", "AN": "ANT", "YD": "YMD"}
#: The graph code back to Comext's, for the API and the codelist.
FORMER_EUROSTAT = ({graph: eurostat for eurostat, graph in FORMER.items()}
                   | {"CSK": "CS", "SCG": "CS"})
#: Comext's CS label carries both countries.
FORMER_LABELS = {"CSK": "Czechoslovakia", "SCG": "Serbia and Montenegro"}


def iso2(alpha3: str) -> str:
    """ISO alpha-2 of an alpha-3 code: 'GRC' → 'GR', not the NUTS alias
    'EL' LocationService prefers."""
    alpha2 = LocationService.alpha3_to_alpha2(alpha3) or alpha3
    return {"EL": "GR", "UK": "GB"}.get(alpha2, alpha2)


def to_graph_code(eurostat: str, year: int) -> str:
    """Eurostat's alpha-2 in ``year`` → the graph's alpha-3 ('RU' → 'RUS',
    Kosovo 'XK' → 'XKX', Serbia 'XS' → 'SRB', the Soviet Union 'SU' →
    'SUN'). Partner codes with no country (QS stores and provisions, XC
    Ceuta, ...) keep their two letters."""
    if eurostat == "CS":
        return "CSK" if year < 1993 else "SCG"
    if eurostat in FORMER:
        return FORMER[eurostat]
    alpha2 = EUROSTAT_ISO2.get(eurostat) or RETIRED_ISO2.get(eurostat, eurostat)
    return LocationService.alpha2_to_alpha3(alpha2) or eurostat


def to_eurostat_code(code: str) -> str:
    """The inverse, for the API and the codelists: 'GRC' → 'GR', 'SRB' → 'XS',
    'CSK' → 'CS'."""
    if len(code) == 2:
        return code
    if code in FORMER_EUROSTAT:
        return FORMER_EUROSTAT[code]
    alpha2 = iso2(code)
    return {iso: ours for ours, iso in EUROSTAT_ISO2.items()}.get(alpha2, alpha2)
