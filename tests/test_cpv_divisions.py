"""GET /cpv/divisions: the CPV divisions named in the reader's language,
from the Publications Office's code list (the theme chips over the feed)."""
from __future__ import annotations

from src.api.routers import cpv
from tests.dishka_fixtures import cleanup_dishka, make_test_client


def _get(path):
    client = make_test_client()
    try:
        return client.get(path)
    finally:
        cleanup_dishka()


def test_every_division_in_the_readers_language():
    en = _get("/cpv/divisions?lang=en").json()
    pt = _get("/cpv/divisions?lang=pt-PT").json()
    assert en["lang"] == "en"
    assert pt["lang"] == "pt"
    codes = [d["code"] for d in en["divisions"]]
    # The 45 divisions of CPV 2008, two digits each, in code order.
    assert len(codes) == 45
    assert codes == sorted(codes)
    assert codes[0] == "03"
    assert "45" in codes
    assert codes[-1] == "98"
    assert [d["code"] for d in pt["divisions"]] == codes
    by_code = {d["code"]: d["label"] for d in en["divisions"]}
    assert "construction" in by_code["45"].lower()
    # Named in Portuguese, not copied from the English.
    assert {d["label"] for d in pt["divisions"]}.isdisjoint(by_code.values())


def test_any_other_language_is_english_and_the_answer_is_cacheable():
    r = _get("/cpv/divisions?lang=xx")
    assert r.status_code == 200
    assert r.json()["lang"] == "en"
    assert r.headers["cache-control"] == "public, max-age=86400"
    assert _get("/cpv/divisions").json()["lang"] == "en"


def test_only_divisions_are_kept_and_the_list_is_read_once(monkeypatch):
    reads = []

    def rows(_path):
        reads.append(1)
        yield "45000000", None, "en", "Construction work", 2
        yield "45200000", "45000000", "en", "Works for complete constructions", 3
        yield "03000000", None, "en", "Agricultural products", 2
    monkeypatch.setattr(cpv, "parse_genericode", rows)
    cpv.divisions_by_lang.cache_clear()
    try:
        assert cpv.divisions_by_lang() == {"en": [
            {"code": "03", "label": "Agricultural products"},
            {"code": "45", "label": "Construction work"},
        ]}
        cpv.divisions_by_lang()
        assert len(reads) == 1
    finally:
        cpv.divisions_by_lang.cache_clear()
