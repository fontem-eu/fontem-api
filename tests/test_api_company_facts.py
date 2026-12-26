"""A company's registry facts: every value its records give, GLEIF's codes named,
a sole trader's street left out, and the endpoint that serves them."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name,protected-access

import pytest

from src.api.routers import company_facts as router
from src.api.routers import countries as c
from src.data import gleif_codes
from src.data.graph import company_facts as cf
from src.etl import build_gleif_codes as build
from tests.dishka_fixtures import cleanup_dishka, make_test_client

GLEIF = {"gmr_id": "carbios", "name": "CARBIOS", "country": "FRA", "lei": "969500M2RCIWO4NO5F08",
         "historic_leis": ["OLDLEI000000000000000", "969500M2RCIWO4NO5F08"],
         "registered_as": "531530228", "registered_at": "RA000189", "jurisdiction": "FR",
         "legal_form": "K65D", "entity_kind": "GENERAL", "registration_status": "ISSUED",
         "active": True, "entity_creation_date": "2011-03-11T00:00:00+01:00",
         "address": "8 RUE DE LA GROLIERE", "postal_code": "63100", "city": "CLERMONT-FERRAND",
         "region": "FR-63", "hq_address": "8 RUE DE LA GROLIERE", "hq_postal_code": "63100",
         "hq_city": "CLERMONT-FERRAND", "hq_region": "FR-63", "hq_country": "FRA"}
INPI = {"gmr_id": "carbios-rne", "name": "Carbios", "country": "FRA",
        "registered_as": "531530228", "activity_code": "72.11Z", "share_capital": 11833941,
        "share_capital_currency": "EUR", "size_category": "PME", "active": True,
        "aliases": ["CARBIOS SA", "Carbios"]}
TED = {"gmr_id": "carbios-ted", "name": "Carbios S.A.", "country": "FRA",
       "notice_cities": ["Clermont-Ferrand", "CLERMONT FERRAND", "Saint-Beauzire"],
       "notice_postal_codes": ["63100"], "notice_nuts": ["FRK24"], "notice_size": "sme",
       "notice_email_domains": ["carbios.com"], "notice_websites": ["carbios.com"],
       "notice_listed": True, "notice_owner_countries": ["FRA"], "notice_natural_person": False}


def test_every_value_of_every_record_once_codes_named():
    out = cf.facts([GLEIF, INPI, TED], "CARBIOS", "fr")
    assert out["records"] == 3
    assert out["person"] is False
    assert out["countries"] == ["FRA"]
    ids = out["identifiers"]
    assert ids["lei"] == ["969500M2RCIWO4NO5F08"]
    assert ids["former_leis"] == ["OLDLEI000000000000000"]          # the current one not again
    assert ids["registrations"][0]["number"] == "531530228"
    assert ids["registrations"][0]["register"]["local_name"] == "Sirene"
    # France's row, not one of its territories'
    assert ids["registrations"][0]["register"]["country"] == "FR"
    assert ids["registrations"][1] == {"number": "531530228", "register": None}
    legal = out["legal"]
    assert legal["legal_forms"] == [{"code": "K65D", "abbr": None, "country": "FR",
                                     "name": "SA à conseil d'administration (s.a.i.)"}]
    assert legal["founded"] == ["2011-03-11"]
    assert legal["active"] == [True]
    assert legal["lei_status"] == ["ISSUED"]
    assert out["activity"] == {"codes": ["72.11Z"], "nuts": [], "size": ["PME"],
                               "share_capital": [{"amount": 11833941.0, "currency": "EUR"}]}
    # The head office at the legal address: once.
    assert out["addresses"] == [{"kind": "legal", "street": "8 RUE DE LA GROLIERE",
                                 "postal_code": "63100", "city": "CLERMONT-FERRAND",
                                 "region": "FR-63", "country": "FRA"}]
    # Other spellings once each, the page's own name not among them.
    assert out["names"] == ["Carbios S.A."]                  # "CARBIOS SA" is the same spelling
    notices = out["notices"]
    assert notices["cities"] == ["Clermont-Ferrand", "Saint-Beauzire"]
    assert notices["listed"] is True
    assert notices["sizes"] == ["sme"]


def test_a_sole_trader_keeps_the_town_not_the_street():
    person = {"gmr_id": "p", "name": "JOÃO MILHEIRO", "country": "PRT",
              "entity_kind": "NATURAL_PERSON", "address": "Rua das Flores 12",
              "postal_code": "4050-262", "city": "Porto"}
    notice = {"gmr_id": "p-ted", "name": "-JOÃO MILHEIRO", "notice_natural_person": True,
              "notice_postal_codes": ["4050-262"], "notice_cities": ["Porto"]}
    out = cf.facts([person, notice], "JOÃO MILHEIRO")
    assert out["person"] is True
    assert out["addresses"] == [{"kind": "legal", "street": None, "postal_code": None,
                                 "city": "Porto", "region": None, "country": "PRT"}]
    assert not out["notices"]["postal_codes"]
    assert out["notices"]["cities"] == ["Porto"]
    assert not out["names"]                                 # "-JOÃO MILHEIRO" is the same name
    assert cf.is_person([{"notice_natural_person": True}])
    assert not cf.is_person([{"entity_kind": "GENERAL"}])


def test_a_different_head_office_is_its_own_address():
    rec = {**GLEIF, "hq_address": "1 Main St", "hq_city": "Dover", "hq_postal_code": None,
           "hq_region": "US-DE", "hq_country": "USA"}
    kinds = [(a["kind"], a["city"]) for a in cf.facts([rec], "X")["addresses"]]
    assert kinds == [("legal", "CLERMONT-FERRAND"), ("hq", "Dover")]


def test_flags_and_dates_read_as_stored():
    assert cf._flag([{"x": False}, {"x": None}], "x") is False
    assert cf._flag([{"x": False}, {"x": True}], "x") is True
    assert cf._flag([{}], "x") is None
    assert cf._day(None) is None

    class _Neo4jDate:
        def iso_format(self):
            return "1978-03-15T00:00:00+02:00"
    assert cf._day(_Neo4jDate()) == "1978-03-15"


def test_legal_forms_and_registers_by_code():
    assert gleif_codes.legal_form("2HBR")["abbr"] == "GmbH"
    assert gleif_codes.legal_form("8888") == {"code": "8888", "name": None, "abbr": None,
                                              "country": None}
    assert gleif_codes.legal_form("Fundación privada")["name"] == "Fundación privada"
    assert gleif_codes.legal_form(None) is None
    assert gleif_codes.register("RA000463")["local_name"] == "Handelsregister"
    assert gleif_codes.register("RA999999") is None
    assert gleif_codes.register("RA123456789") == {"code": "RA123456789", "name": None}


def test_a_legal_form_reads_in_the_readers_language_when_the_list_has_it():
    belgian = next(code for code, e in gleif_codes._codes()["elf"].items()
                   if e["country"] == "BE" and {"fr", "nl"} <= {lg for lg, _ in e["names"]})
    entry = gleif_codes._codes()["elf"][belgian]
    fr = next(n for lg, n in entry["names"] if lg == "fr")
    nl = next(n for lg, n in entry["names"] if lg == "nl")
    assert gleif_codes.legal_form(belgian, "fr")["name"] == fr
    assert gleif_codes.legal_form(belgian, "nl")["name"] == nl
    assert gleif_codes.legal_form(belgian, "sv")["name"] == entry["names"][0][1]


def test_without_the_file_codes_read_as_text(monkeypatch, tmp_path):
    gleif_codes._codes.cache_clear()
    monkeypatch.setattr(gleif_codes, "FILE", tmp_path / "missing.json.gz")
    try:
        assert gleif_codes.legal_form("2HBR")["name"] == "2HBR"
        assert gleif_codes.register("RA000463") == {"code": "RA000463", "name": None}
    finally:
        gleif_codes._codes.cache_clear()


def test_the_code_lists_are_read_from_gleifs_csv():
    elf = build.legal_forms(
        '\ufeff"ELF Code","Country Code (ISO 3166-1)","Country sub-division code (ISO 3166-2)",'
        '"Entity Legal Form name Local name","Language Code (ISO 639-1)",'
        '"Entity Legal Form name Transliterated name (per ISO 01-140-10)",'
        '"Abbreviations Local language","ELF Status ACTV/INAC"\n'
        '"X1","BE","","société anonyme","fr","","SA;S.A.","ACTV"\n'
        '"X1","BE","","naamloze vennootschap","nl","","NV","ACTV"\n')
    assert elf["X1"] == {"country": "BE", "region": None, "status": "ACTV",
                         "names": [["fr", "société anonyme"], ["nl", "naamloze vennootschap"]],
                         "abbr": ["SA", "S.A.", "NV"]}
    ra = build.registers(
        '"Registration Authority Code","Country Code","International name of Register",'
        '"Local name of Register","Website"\n'
        '"RA1","FR","Register of Companies (Sirene)","Sirene","https://x"\n'
        '"RA1","GF","Register of Companies (Sirene)","Sirene","https://x"\n')
    assert ra["RA1"]["country"] == "FR"
    assert ra["RA1"]["website"] == "https://x"


# ── the endpoint ──────────────────────────────────────────────────

class _Result:
    def __init__(self, row):
        self._row = row

    def single(self):
        return self._row


class _Session:
    def __init__(self, records):
        self.records, self.queries = records, 0

    def run(self, query, **params):
        assert "apoc.path.subgraphNodes" in query
        assert params == {"gid": "carbios"}
        self.queries += 1
        return _Result({"name": "CARBIOS", "records": self.records} if self.records else None)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Neo4j:
    def __init__(self, session):
        self._session = session

    def session(self):
        return self._session


@pytest.fixture(autouse=True)
def _fresh_cache():
    c._cache.clear()
    yield
    c._cache.clear()


@pytest.fixture
def api():
    made = []

    def make(session):
        client = make_test_client(neo4j_client=_Neo4j(session))
        made.append(client)
        return client
    yield make
    cleanup_dishka()


def test_the_endpoint_serves_the_facts_and_their_sources(api):
    resp = api(_Session([GLEIF, INPI, TED])).get("/companies/carbios/facts?lang=fr")
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "CARBIOS"
    assert body["identifiers"]["lei"] == ["969500M2RCIWO4NO5F08"]
    names = " | ".join(s["name"] for s in body["sources"])
    assert "GLEIF" in names
    assert "Registre national des entreprises" in names
    assert "TED" in names


def test_sources_follow_the_facts_found():
    only_notices = cf.facts([TED], "X")
    assert router._producers(only_notices, ["FRA"]) == ["load_ted_company_profiles"]
    sec = cf.facts([{"gmr_id": "a", "name": "A", "cik": "0000320193"}], "A")
    assert router._producers(sec, []) == ["load_us_companies"]
    latvian = cf.facts([{"gmr_id": "l", "name": "L", "share_capital": 2800, "country": "LVA"}], "L")
    assert router._producers(latvian, ["LVA"]) == ["register_lv"]


def test_an_unknown_company_is_404(api):
    assert api(_Session([])).get("/companies/carbios/facts").status_code == 404


def test_answers_are_cached_per_company_and_language(api):
    session = _Session([GLEIF])
    client = api(session)
    client.get("/companies/carbios/facts?lang=fr")
    client.get("/companies/carbios/facts?lang=fr")
    assert session.queries == 1
    client.get("/companies/carbios/facts?lang=de")
    assert session.queries == 2
