"""The countries ``osm.country`` is built for: the stats store's NUTS-0 set.

Keyed by NUTS-0 code, like every country in the store, so Greece is ``EL``
while OpenStreetMap tags it ``GR``. EU membership comes from the store's own
list rather than from anything in OSM.
"""
from __future__ import annotations

from dataclasses import dataclass

import pycountry

from src.stats_etl.countries import EU27, NUTS0_ALPHA3


@dataclass(frozen=True)
class Country:
    code: str               # NUTS-0: "FR", "EL"
    iso2: str               # as OSM tags it: "FR", "GR"
    name: str | None        # English; None falls back to the NUTS name
    in_eu: bool


def reference_countries() -> list[Country]:
    out = []
    for code in sorted(NUTS0_ALPHA3):
        iso2 = "GR" if code == "EL" else code
        record = pycountry.countries.get(alpha_2=iso2)   # Kosovo has none
        out.append(Country(code, iso2, record.name if record else None, code in EU27))
    return out
