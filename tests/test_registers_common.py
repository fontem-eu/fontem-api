"""The national-register ETL toolkit (src/etl/registers/common.py, Zucman Z2):
person ids, content hashes, the cache that keeps a monthly run from
re-resolving and re-emitting what did not change."""
from src.etl import gmr_id
from src.etl.registers.common import (
    MemoryState,
    content_hash,
    plan,
)


def test_a_person_id_is_its_register_record():
    a = gmr_id.from_ftm("lv_business_register", "lv-00003dc2")
    assert a == gmr_id.from_ftm("lv_business_register", "lv-00003dc2")
    assert a != gmr_id.from_ftm("ee_ariregister", "lv-00003dc2")


def test_the_hash_ignores_what_changes_every_export():
    rec = {"id": "x", "schema": "Person", "properties": {"name": ["A B"]},
           "first_seen": "2023-08-26T11:04:49", "last_seen": "2026-11-14T18:06:04"}
    later = {**rec, "last_seen": "2026-12-14T18:06:04", "last_change": "2026-12-01"}
    assert content_hash(rec) == content_hash(later)
    assert content_hash(rec) != content_hash({**rec, "properties": {"name": ["A C"]}})


def test_the_hash_ignores_property_value_order():
    a = {"schema": "Directorship", "properties": {"role": ["BOARD_MEMBER", "EXECUTIVE_BOARD"]}}
    b = {"schema": "Directorship", "properties": {"role": ["EXECUTIVE_BOARD", "BOARD_MEMBER"]}}
    assert content_hash(a) == content_hash(b)


def test_plan_splits_new_changed_and_unchanged():
    state = MemoryState()
    state.remember("lv", "entity", [("a", "h1", "g-a"), ("b", "h2", "g-b")])
    out = plan(state, "lv", "entity", [("a", "h1"), ("b", "h2-new"), ("c", "h3")])
    assert out.unchanged == {"a": "g-a"}
    assert out.changed == {"b": "g-b"}
    assert out.new == ["c"]


def test_the_version_marks_a_loaded_export():
    state = MemoryState()
    assert state.last_version("lv") is None
    state.set_version("lv", "20261114180604-kqv", {"companies": 3})
    assert state.last_version("lv") == "20261114180604-kqv"
