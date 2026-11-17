"""Which OpenStreetMap objects become places, and what kinds they get.

A place is a node, or a closed way or multipolygon (an area), carrying at
least one tag a rule below accepts. Each accepted tag becomes a *kind*,
written ``key=value`` ("amenity=cafe", "shop=bakery"), and a place keeps
all of its kinds: a hotel with a restaurant is both. Queries filter on
kinds, so "cafés in Paris" is ``kinds @> '{amenity=cafe}'`` inside Paris.

The keys that describe what a place *is* (amenity, shop, tourism, ...)
are taken with every value: the everyday things (benches, bakeries, bus
stops, playgrounds) are the point. Keys that mostly describe
infrastructure (man_made, power, railway, highway, ...) are taken only
for the values that are places, because their other values are counted
in the millions and are not somewhere anyone goes: pylons, manholes,
street cabinets, road segments.

Lines are never places: a road or a railway is a way that does not close.
Administrative boundaries are loaded separately, as areas to count in.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    """One OSM key: every value (``values`` None) or only those listed,
    minus ``skip``."""
    key: str
    values: frozenset[str] | None = None
    skip: frozenset[str] = frozenset()

    def accepts(self, value: str) -> bool:
        if value in self.skip:
            return False
        return self.values is None or value in self.values


def _only(*values: str) -> frozenset[str]:
    return frozenset(values)


#: "no" negates a tag ("shop=no": not a shop) on every key.
NEGATIONS = frozenset({"no", "none"})

#: emergency=* on a road is an access rule ("emergency=yes": ambulances
#: may pass), not an emergency facility.
ACCESS_VALUES = frozenset({"yes", "no", "designated", "destination",
                           "private", "permissive", "official", "permit",
                           "unknown"})

RULES: tuple[Rule, ...] = (
    # What a place is, every value.
    Rule("amenity", skip=_only("parking_space")),  # one per parking bay
    Rule("shop"),
    Rule("tourism"),
    Rule("leisure"),
    Rule("office"),
    Rule("craft"),
    Rule("healthcare"),
    Rule("education"),
    Rule("historic"),
    Rule("military"),
    Rule("industrial"),          # factory, warehouse, port, refinery, mine ...
    Rule("emergency", skip=ACCESS_VALUES),
    # Infrastructure keys, only the values that are places.
    Rule("man_made", _only(
        "works", "water_works", "wastewater_plant", "water_tower",
        "pumping_station", "reservoir_covered", "storage_tank", "silo",
        "gasometer", "kiln", "chimney", "lighthouse", "windmill",
        "watermill", "tower", "mast", "observatory", "telescope",
        "beacon", "mineshaft", "adit", "petroleum_well",
        "offshore_platform", "monitoring_station", "bunker_silo",
        "crane", "obelisk")),
    Rule("telecom", _only("data_center", "exchange")),
    Rule("power", _only("plant", "substation")),
    Rule("aeroway", _only("aerodrome", "heliport", "helipad", "terminal",
                          "spaceport")),
    Rule("railway", _only("station", "halt", "tram_stop",
                          "subway_entrance")),
    Rule("public_transport", _only("station")),
    Rule("highway", _only("bus_stop", "services", "rest_area")),
    Rule("place", _only("city", "town", "village", "hamlet", "suburb",
                        "quarter", "neighbourhood")),
)

#: Every key a place can be found by: the C++ prefilter of the first pass.
PLACE_KEYS: tuple[str, ...] = tuple(r.key for r in RULES)


def kinds(tags) -> list[str]:
    """The ``key=value`` kinds a tag set qualifies for, in rule order.

    ``tags`` is anything with ``get(key)`` (a dict, or pyosmium's
    TagList). A value listing several ("cafe;bar") yields each.
    """
    out: list[str] = []
    for rule in RULES:
        raw = tags.get(rule.key)
        if not raw:
            continue
        for value in (v.strip() for v in raw.split(";")):
            if value and value not in NEGATIONS and rule.accepts(value):
                kind = f"{rule.key}={value}"
                if kind not in out:
                    out.append(kind)
    return out


def admin_level(tags) -> int | None:
    """The admin_level of an administrative boundary, or None.

    OSM uses 2 for countries and up to 11 for the smallest subdivisions;
    what each level means differs by country (8 is a commune in France,
    a Gemeinde in Germany).
    """
    if tags.get("boundary") != "administrative":
        return None
    try:
        level = int(tags.get("admin_level", ""))
    except ValueError:
        return None
    return level if 2 <= level <= 11 else None
