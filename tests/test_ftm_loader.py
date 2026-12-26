"""FtM loader: company-only classification, relationships, identity, events.

Company and relationship records are copied from OpenSanctions'
lv_business_register (version 20261114180604-kqv) and sk_rpvs
(20261119202722-luw) exports. Person records are synthetic: the graph keeps
no people, and neither do its fixtures.
"""
# pylint: disable=missing-function-docstring,missing-class-docstring
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fontem_event_schemas import validate

from src.etl import gmr_id
from src.etl import load_ftm as ftm
from src.etl._hooks import ResolveMatch, ResolveResult

LV = ftm.PROFILES["lv_business_register"]
SK = ftm.PROFILES["sk_rpvs"]
ICIJ = ftm.PROFILES["icij_offshoreleaks"]


def _company(cid, name, reg, **extra):
    props = {"jurisdiction": ["lv"], "registrationNumber": [reg], "name": [name],
             "legalForm": ["Sabiedrība ar ierobežotu atbildību"]}
    props.update(extra)
    return {"id": cid, "schema": "Company", "properties": props}


VALKA = _company("oc-companies-lv-000301757",
                 "Valsts Valkas specializētā pārvietojamā mehanizētā kolona", "000301757",
                 legalForm=["Valsts uzņēmums"], status=["L"],
                 incorporationDate=["1991-08-30"], dissolutionDate=["2003-11-12"])
LAUKCELTNIEKS = _company(
    "oc-companies-lv-40003021786",
    "LAUKCELTNIEKS Sabiedrība ar ierobežotu atbildību uzņēmēju apvienība", "40003021786",
    incorporationDate=["1991-08-19"])
EUCLIDIAN = _company("oc-companies-lv-40003783265", 'SIA "Euclidian Software Group"',
                     "40003783265")
DL1 = _company("oc-companies-lv-40203694468", 'SIA "DL1"', "40203694468")
BN1 = _company("oc-companies-lv-45403041374", 'SIA "BN1"', "45403041374")
NCC = _company("oc-companies-lv-40001005683", 'SIA "NCC BALTIC"', "40001005683",
               previousName=['Sabiedrība ar ierobežotu atbildību "PAPARDES"'],
               status=["L"], dissolutionDate=["2025-04-14"])
BALTICANZ = _company("oc-companies-lv-40203214257", 'Pilnsabiedrība "BalticAnz"',
                     "40203214257", legalForm=["Pilnsabiedrība"])
BC_LTD = {"id": "lv-company-0708834-b-c-ltd", "schema": "LegalEntity",
          "properties": {"name": ["0708834 B.C.LTD"]}}
SOLE_TRADER = _company("oc-companies-lv-40001002259", 'IK "Jānis Paraugs"', "40001002259",
                       legalForm=["Individuālais komersants"])
PERSON = {"id": "lv-person-synthetic", "schema": "Person",
          "properties": {"name": ["Anna Paraugs"], "idNumber": ["010101-*****"]}}

OWN_CC = {"id": "lv-owner-oc-companies-lv-000301757-oc-companies-lv-40003021786",
          "schema": "Ownership", "properties": {
              "sharesCurrency": ["LVL"], "sharesCount": ["3.0"], "role": ["OWNER"],
              "sharesValue": ["50.00"], "owner": ["oc-companies-lv-000301757"],
              "startDate": ["1992-01-28"], "asset": ["oc-companies-lv-40003021786"]}}
OWN_FOREIGN = {"id": "lv-owner-lv-company-0708834-b-c-ltd-oc-companies-lv-40003783265",
               "schema": "Ownership", "properties": {
                   "sharesValue": ["14.00"], "owner": ["lv-company-0708834-b-c-ltd"],
                   "asset": ["oc-companies-lv-40003783265"], "startDate": ["2015-06-29"],
                   "sharesCount": ["55.0"], "sharesCurrency": ["EUR"], "role": ["OWNER"]}}
OWN_MIXED = {"id": "lv-owner-92942262", "schema": "Ownership", "properties": {
    "asset": ["oc-companies-lv-45403041374"], "sharesCount": ["2.0"],
    "startDate": ["2025-11-10"], "sharesCurrency": ["EUR"],
    "owner": ["oc-companies-lv-40203694468", "lv-person-synthetic"],
    "sharesValue": ["150.00"], "role": ["OWNER"]}}
DIR_CC = {"id": "lv-directorship-oc-companies-lv-40001005683-oc-companies-lv-40203214257",
          "schema": "Directorship", "properties": {
              "director": ["oc-companies-lv-40001005683"], "startDate": ["2019-05-30"],
              "role": ["MEMBER"], "organization": ["oc-companies-lv-40203214257"]}}
OWN_BY_SOLE_TRADER = {"id": "lv-owner-x", "schema": "Ownership", "properties": {
    "owner": ["oc-companies-lv-40001002259"], "asset": ["oc-companies-lv-45403041374"]}}
OWN_DANGLING = {"id": "lv-owner-y", "schema": "Ownership", "properties": {
    "owner": ["oc-companies-lv-40001005683"], "asset": ["oc-companies-lv-not-in-file"]}}

LATVIA = [VALKA, LAUKCELTNIEKS, EUCLIDIAN, DL1, BN1, NCC, BALTICANZ, BC_LTD, SOLE_TRADER,
          PERSON, OWN_CC, OWN_FOREIGN, OWN_MIXED, DIR_CC, OWN_BY_SOLE_TRADER, OWN_DANGLING]

SK_COMPANY = {"id": "oo-00012c92c832129362110be1abbed965d860a3a8", "schema": "LegalEntity",
              "properties": {"registrationNumber": ["50157159"],
                             "legalForm": ["PravnickaOsoba",
                                           "Spoločnosť s ručením obmedzeným"],
                             "name": ["BUCHEL PETER s.r.o."]}}
SK_FOREIGN = {"id": "oo-foreign", "schema": "LegalEntity", "properties": {
    "registrationNumber": ["HRB 1234"], "name": ["Beispiel Holding GmbH"],
    "legalForm": ["Zahraničná osoba, právnická osoba so sídlom mimo územia SR"]}}
SK_SOLE_TRADER = {"id": "oo-sole", "schema": "LegalEntity", "properties": {
    "registrationNumber": ["12345678"], "name": ["Ján Vzorový"],
    "legalForm": ["FyzickaOsobaPodnikatel"]}}


def _collect(entities, profile=LV):
    stats = ftm.Stats()
    kinds = ftm.classify(entities, profile, stats)
    return stats, ftm.collect_edges(entities, kinds, stats)


class TestCompanyOnly:
    def test_people_and_sole_traders_are_dropped_and_counted(self):
        stats, _ = _collect(LATVIA)
        assert (stats.persons, stats.person_like, stats.orgs) == (1, 1, 8)

    def test_only_relationships_between_legal_entities_survive(self):
        stats, edges = _collect(LATVIA)
        pairs = {(e.src, e.dst, e.schema) for e in edges}
        assert pairs == {
            ("oc-companies-lv-000301757", "oc-companies-lv-40003021786", "Ownership"),
            ("lv-company-0708834-b-c-ltd", "oc-companies-lv-40003783265", "Ownership"),
            ("oc-companies-lv-40203694468", "oc-companies-lv-45403041374", "Ownership"),
            ("oc-companies-lv-40001005683", "oc-companies-lv-40203214257", "Directorship"),
        }
        # the co-owning person and the sole trader's stake are the two drops
        assert stats.edges_person == 2
        assert stats.edges_unknown_endpoint == 1
        assert dict(stats.kept_by_schema) == {"Ownership": 3, "Directorship": 1}

    def test_a_shared_statement_is_flagged(self):
        _, edges = _collect(LATVIA)
        mixed = next(e for e in edges if e.ftm_id == "lv-owner-92942262")
        assert dict(mixed.props)["statement_parties"] == 2

    def test_edge_keeps_role_shares_and_dates(self):
        _, edges = _collect(LATVIA)
        edge = next(e for e in edges if e.schema == "Ownership" and e.src.endswith("000301757"))
        assert dict(edge.props) == {"role": "OWNER", "shares_count": 3.0, "shares_value": "50.00",
                                    "shares_currency": "LVL", "ftm_schema": "Ownership"}
        assert (edge.valid_from, edge.valid_to) == ("1992-01-28", None)

    @pytest.mark.parametrize("name,kept", [
        ("MOSSACK FONSECA & CO. (BAHAMAS) LIMITED", True),
        ("Appleby Trust (Mauritius) Ltd.", True),
        ("Portcullis TrustNet (BVI) Limited", True),
        ("BEARER 1", False),
        ("John Example", False),
        ("Fundación Ejemplo", True),
        ("Example Holdings S.A.", True),
        ("4finance Holding S.A.", True),
    ])
    def test_untyped_officers_need_a_legal_form_word(self, name, kept):
        entity = {"id": "icij-1", "schema": "LegalEntity", "properties": {"name": [name]}}
        assert ftm.person_like(entity, ICIJ) is not kept

    def test_typed_registers_trust_their_legal_entities(self):
        assert not ftm.person_like(BC_LTD, LV)


class TestOrg:
    def test_latvian_register_entry(self):
        org = ftm.org_from_entity(VALKA, LV)
        assert (org.country, org.registered_as, org.active, org.created) == \
            ("LVA", "000301757", False, "1991-08-30")
        assert org.legal_form == "Valsts uzņēmums"

    def test_previous_names_become_aliases(self):
        assert ftm.org_from_entity(NCC, LV).aliases == \
            ('Sabiedrība ar ierobežotu atbildību "PAPARDES"',)

    def test_slovak_register_entries_default_to_slovakia_and_prefer_the_label(self):
        org = ftm.org_from_entity(SK_COMPANY, SK)
        assert (org.country, org.registered_as, org.legal_form) == \
            ("SVK", "50157159", "Spoločnosť s ručením obmedzeným")

    def test_foreign_entries_get_no_default_country(self):
        assert ftm.org_from_entity(SK_FOREIGN, SK).country is None

    def test_slovak_sole_traders_are_people(self):
        assert ftm.person_like(SK_SOLE_TRADER, SK)

    def test_a_foreign_owner_without_country_has_none(self):
        org = ftm.org_from_entity(BC_LTD, LV)
        assert (org.country, org.registered_as) == (None, None)


def _org(**kw):
    base = {"ftm_id": "f1", "schema": "Company", "name": 'SIA "DL1"', "country": "LVA"}
    base.update(kw)
    return ftm.Org(**base)


def _result(hint, match=None, candidates=()):
    return ResolveResult(hint=hint, match=match, candidates=list(candidates),
                         normalised_country="LVA")


def _match(gid, tier="registered_as", lei=None):
    return ResolveMatch(gmr_id=gid, name="n", country="LVA", lei=lei, tier=tier,
                        confidence=0.98)


class TestIdentity:
    def test_minting_order(self):
        assert ftm.mint(_org(lei="529900T8BM49AURSDO55"))[1] == "new_lei"
        assert ftm.mint(_org(vat="LV40203694468")) == \
            (gmr_id.from_vat("LVA", "LV40203694468"), "new_vat")
        assert ftm.mint(_org(registered_as="40203694468")) == \
            (gmr_id.from_national_id("LVA", "40203694468"), "new_national_id")
        assert ftm.mint(_org()) == (gmr_id.from_name("LVA", 'SIA "DL1"'), "new_name")
        assert ftm.mint(_org(country=None, name="0708834 B.C.LTD", ftm_id="lv-company-x")) == \
            (gmr_id.from_name("XX", "ftm:lv-company-x"), "new_ftm_id")

    def test_the_register_number_reaches_the_resolver(self):
        seen = {}

        def resolver(**kw):
            seen.update(kw)
            return _result("matched", _match("g1"))
        res = ftm.resolve_org(_org(registered_as="40203694468"), resolver=resolver)
        assert (res.gmr_id, res.tier, res.created) == ("g1", "registered_as", False)
        assert (seen["registered_as"], seen["country"]) == ("40203694468", "LVA")

    def test_exact_twins_go_to_the_lei_bearing_node(self):
        twins = [_match("ted", "name_country"),
                 _match("gleif", "name_country", "529900T8BM49AURSDO55")]
        res = ftm.resolve_org(_org(), resolver=lambda **_: _result("ambiguous", candidates=twins))
        assert (res.gmr_id, res.tier) == ("gleif", "name_country_twins")

    def test_fuzzy_candidates_are_never_taken(self):
        res = ftm.resolve_org(_org(), resolver=lambda **_: _result(
            "ambiguous", candidates=[_match("a", "fuzzy"), _match("b", "fuzzy")]))
        assert res.created
        assert res.tier == "new_name"

    def test_unreachable_resolver_is_marked(self):
        assert ftm.resolve_org(_org(), resolver=lambda **_: None).tier == "new_name_unresolved"

    def test_a_latvian_register_number_implies_its_vat(self):
        lv = ftm.PROFILES["lv_business_register"]
        assert ftm.vat_hint(_org(registered_as="40003353498"), lv) == "LV40003353498"
        assert ftm.vat_hint(_org(registered_as="40003353498", vat="LV1"), lv) is None
        assert ftm.vat_hint(_org(registered_as="40003353498", country="EST"), lv) is None
        assert ftm.vat_hint(_org(), lv) is None
        assert ftm.vat_hint(_org(registered_as="40003353498"), ftm.Profile()) is None

    def test_the_derived_vat_finds_a_company_held_only_by_vat(self):
        calls = []

        def resolver(**kw):
            calls.append(kw)
            if kw.get("vat") == "LV40003353498":
                return _result("matched", _match("vat-node", "vat"))
            return _result("no_match")
        res = ftm.resolve_org(_org(registered_as="40003353498"), resolver=resolver,
                              derived_vat="LV40003353498")
        assert (res.gmr_id, res.tier, res.created) == ("vat-node", "vat_from_register", False)
        assert calls[0].get("vat") is None
        assert len(calls) == 2
        # The derived number is a lookup only: it never reaches a minted id.
        assert ftm.mint(_org(registered_as="40003353498"))[1] == "new_national_id"

    def test_the_register_number_outranks_the_derived_vat(self):
        # A company an earlier run minted by register number keeps its node:
        # asking the derived VAT first would move its edges to a VAT twin.
        calls = []

        def resolver(**kw):
            calls.append(kw)
            return _result("matched", _match("minted-earlier", "registered_as"))
        res = ftm.resolve_org(_org(registered_as="40003353498"), resolver=resolver,
                              derived_vat="LV40003353498")
        assert res.gmr_id == "minted-earlier"
        assert len(calls) == 1

    def test_only_a_vat_match_is_taken_from_the_derived_lookup(self):
        def resolver(**kw):
            if kw.get("vat"):
                return _result("matched", _match("same-name", "name_country"))
            return _result("no_match")
        res = ftm.resolve_org(_org(registered_as="40003353498"), resolver=resolver,
                              derived_vat="LV40003353498")
        assert res.created
        assert res.tier == "new_national_id"


class TestEmit:
    def test_new_companies_then_edges_and_every_payload_validates(self):
        _, edges = _collect(LATVIA)
        orgs = [ftm.org_from_entity(e, LV) for e in (VALKA, LAUKCELTNIEKS, BC_LTD, EUCLIDIAN)]
        resolved = [ftm.Resolved("11111111-1111-1111-1111-111111111111", "registered_as", False),
                    ftm.Resolved(gmr_id.from_national_id("LVA", "40003021786"),
                                 "new_national_id", True),
                    ftm.Resolved(gmr_id.from_name("XX", "ftm:lv-company-0708834-b-c-ltd"),
                                 "new_ftm_id", True),
                    ftm.Resolved("22222222-2222-2222-2222-222222222222", "name_country", False)]
        emit = MagicMock()
        summary = ftm.emit_all(emit, orgs, resolved, edges, "lv_business_register")
        # two edges have both ends among these four orgs
        assert summary == {"companies_created": 2, "edges": 2}
        calls = emit.upsert.call_args_list
        assert [c.args[0] for c in calls] == ["UpsertCompany"] * 2 + ["UpsertRelationship"] * 2
        for call in calls:
            validate(call.args[0], 1, call.kwargs["payload"])
        company = calls[0].kwargs["payload"]
        assert company["registered_as"] == "40003021786"
        assert company["country"] == "LVA"
        assert "address" not in company
        assert "legal_form" not in company
        own = calls[2].kwargs["payload"]
        assert own["predicate"] == "owns"
        assert own["src_iri"].endswith("Company/11111111-1111-1111-1111-111111111111")
        assert own["properties"]["source_dataset"] == "lv_business_register"
        assert own["properties"]["ftm_id"] == OWN_CC["id"]
        assert own["valid_from"] == "1992-01-28"
        assert calls[2].kwargs["iri"].endswith(
            "Relationship/11111111-1111-1111-1111-111111111111-owns-"
            + gmr_id.from_national_id("LVA", "40003021786"))

    def test_predicates_map_to_relationship_types_the_graph_does_not_already_use(self):
        assert {p for _, _, p in ftm.EDGES.values()} == \
            {"owns", "controls", "directorOf", "representativeOf"}


def _write(tmp_path, entities):
    path = tmp_path / "entities.ftm.json"
    path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entities))
    return path


UNLINKED = _company("oc-companies-lv-40000000001", 'SIA "Bez Saitēm"', "40000000001")


def test_only_linked_resolves_just_the_endpoints(tmp_path, monkeypatch):
    path = _write(tmp_path, LATVIA + [UNLINKED])
    seen = []

    def resolver(**kw):
        seen.append(kw["name"])
        return _result("no_match")
    monkeypatch.setattr(ftm, "resolve_entity", resolver)
    summary = ftm.run(path, "lv_business_register", only_linked=True, dry_run=True)
    assert summary["orgs"] == 8
    assert summary["edges_kept"] == 4
    assert not {'IK "Jānis Paraugs"', "Anna Paraugs", 'SIA "Bez Saitēm"'} & set(seen)


def test_refuses_to_mint_blind_when_the_consolidator_never_answers(tmp_path, monkeypatch):
    path = _write(tmp_path, LATVIA)
    monkeypatch.setattr(ftm, "resolve_entity", lambda **_: None)
    monkeypatch.setitem(__import__("sys").modules, "fontem_events",
                        SimpleNamespace(EventLog=None))  # would fail if touched
    with pytest.raises(SystemExit):
        ftm.run(path, "lv_business_register", only_linked=False, dry_run=False)


def test_the_latvian_profile_loads_only_linked_companies_by_default(tmp_path, monkeypatch):
    path = _write(tmp_path, LATVIA + [UNLINKED])
    monkeypatch.setattr(ftm, "resolve_entity", lambda **_: _result("no_match"))
    assert ftm.run(path, "lv_business_register", dry_run=True)["orgs"] == 8
    assert ftm.run(path, "lv_business_register", only_linked=False, dry_run=True)["orgs"] == 9


def test_several_datasets_run_and_one_failure_fails_the_run(monkeypatch):
    seen = []

    def fake(name, **_):
        seen.append(name)
        if name == "broken":
            raise RuntimeError("index unreachable")
        return {"orgs": 1}
    monkeypatch.setattr(ftm, "run_opensanctions", fake)
    with pytest.raises(SystemExit):
        ftm.main(["--dataset", "broken", "--dataset", "lv_business_register", "--dry-run"])
    assert seen == ["broken", "lv_business_register"]
    seen.clear()
    ftm.main(["--dataset", "lv_business_register", "--dry-run"])
    assert seen == ["lv_business_register"]


def test_the_description_says_people_are_left_out_and_latvia_moved():
    """This importer still drops people; Latvia's register, people included,
    is its own dataset now (register_lv), and the catalogue says so."""
    assert "people dropped" in ftm.DESCRIPTION.coverage
    assert "register_lv" in ftm.DESCRIPTION.coverage
    assert ftm.DESCRIPTION.producer == ftm.PRODUCER


def test_main_reads_a_local_file(tmp_path, monkeypatch):
    path = _write(tmp_path, [VALKA, PERSON])
    monkeypatch.setattr(ftm, "resolve_entity", lambda **_: _result("no_match"))
    ftm.main(["--file", str(path), "--dataset-name", "lv_business_register", "--dry-run"])
