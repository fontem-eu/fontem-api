"""Which tags make a place, and the kinds a place gets."""
from __future__ import annotations

# pylint: disable=missing-function-docstring

from src.osm_etl.catalogue import admin_level, kinds


def test_a_value_listing_several_yields_each_kind():
    assert kinds({"amenity": "cafe;bar"}) == ["amenity=cafe", "amenity=bar"]


def test_a_place_keeps_every_kind_in_rule_order():
    assert kinds({"tourism": "hotel", "amenity": "restaurant"}) == [
        "amenity=restaurant", "tourism=hotel"]


def test_negated_and_access_values_are_not_places():
    assert not kinds({"shop": "no"})
    assert not kinds({"emergency": "yes"})            # who may drive on a road
    assert kinds({"emergency": "fire_hydrant"}) == ["emergency=fire_hydrant"]


def test_infrastructure_keys_take_only_the_values_that_are_places():
    assert kinds({"man_made": "works"}) == ["man_made=works"]
    assert not kinds({"man_made": "manhole"})
    assert kinds({"power": "plant"}) == ["power=plant"]
    assert not kinds({"power": "tower"})
    assert kinds({"highway": "bus_stop"}) == ["highway=bus_stop"]
    assert not kinds({"highway": "residential"})


def test_everyday_things_are_places_but_parking_bays_are_not():
    assert kinds({"amenity": "bench"}) == ["amenity=bench"]
    assert kinds({"amenity": "parking"}) == ["amenity=parking"]
    assert not kinds({"amenity": "parking_space"})


def test_admin_level_reads_administrative_boundaries_only():
    assert admin_level({"boundary": "administrative", "admin_level": "8"}) == 8
    assert admin_level({"boundary": "administrative", "admin_level": "x"}) is None
    assert admin_level({"boundary": "administrative", "admin_level": "12"}) is None
    assert admin_level({"boundary": "political", "admin_level": "2"}) is None
