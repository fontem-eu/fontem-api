"""RRF top-100 final recipients: identifiers, folding, resolution, events.

Rows are copied from the Scoreboard export of 2026-11-22 that the loader
ships with (src/etl/data/rrf/rrf_top100_2026-11-22.xlsx).
"""
# pylint: disable=missing-function-docstring,missing-class-docstring
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fontem_event_schemas import validate

from src.etl import gmr_id
from src.etl import load_rrf_recipients as rrf
from src.etl._hooks import ResolveMatch, ResolveResult

HEADER = ("Country", "Recipient", "Identification number <br/>(for legal persons)",
          "Associated measure(s)", "Amounts (€)", "Recipient List Measure Descriptions")


def ident(alpha3, raw):
    i = rrf.normalise_identifier(alpha3, raw)
    return i.vat, i.national_id


class TestIdentifiers:
    @pytest.mark.parametrize("alpha3,raw,expected", [
        ("BEL", "0316380841", ("BE0316380841", None)),        # enterprise number = VAT
        ("BGR", "000695388", ("BG000695388", None)),
        ("ITA", "01008081000", ("IT01008081000", None)),
        ("PRT", "PT503933813", ("PT503933813", None)),
        ("ESP", "Q2801660H", ("ESQ2801660H", None)),
        ("GRC", "090000045", ("EL090000045", None)),          # Greece is EL in VAT
        ("HRV", "HR$8647229584", (None, "8647229584")),       # '$' noise; 10 digits ≠ OIB
        ("HRV", "HR$89246742324", ("HR89246742324", None)),
        ("FIN", "1010547-1", ("FI10105471", None)),
        ("HUN", "15799658-2-41", ("HU15799658", None)),
        ("SWE", "202100-1975", ("SE202100197501", None)),
        ("CZE", "216208", ("CZ00216208", None)),              # IČO padded to 8
        ("FRA", "404833048", ("FR83404833048", None)),        # SIREN → VAT key
        ("IRL", "4000374D", ("IE4000374D", None)),
        ("IRL", "297717", (None, "297717")),                  # CRO number
        ("CYP", "90000210Z", ("CY90000210Z", None)),
        ("CYP", "60051965Υ", ("CY60051965Y", None)),          # Greek upsilon
        ("CYP", "ΗΕ 622", (None, "HE622")),                   # Greek eta-epsilon
    ])
    def test_vat_or_national_id(self, alpha3, raw, expected):
        assert ident(alpha3, raw) == expected

    @pytest.mark.parametrize("alpha3,raw,national", [
        ("AUT", "R009Y677W", "R009Y677W"),
        ("EST", "12071991", "12071991"),
        ("LTU", "288779560", "288779560"),    # would pass LT VAT regex; it is a company code
        ("NLD", "30124359", "30124359"),
        ("SVK", "SK00626031", "00626031"),    # IČO with an SK prefix, not a VAT
    ])
    def test_registry_numbers_never_become_vats(self, alpha3, raw, national):
        assert ident(alpha3, raw) == (None, national)

    def test_german_register_entries_keep_the_court(self):
        assert ident("DEU", "HRB 6609 Braunschweig") == (None, "HRB 6609 BRAUNSCHWEIG")
        assert ident("DEU", "HRA 10404 Dresden") == (None, "HRA 10404 DRESDEN")
        assert ident("DEU", "DE199861757") == ("DE199861757", None)

    def test_irish_charity_numbers(self):
        assert ident("IRL", "Registered Charities Number 20083526") == (None, "CHY20083526")

    @pytest.mark.parametrize("raw", ["#", "1", "47", "HR", "", None])
    def test_placeholders_give_no_identity(self, raw):
        assert ident("MLT", raw) == (None, None)


class TestNamesAndMeasures:
    def test_cvr_suffix_is_dropped(self):
        assert rrf.clean_name("Volkswagen Semler Finans Danmark A/S (CVR: 40861246)") == \
            "Volkswagen Semler Finans Danmark A/S"

    def test_measures_split_on_bullets_and_lines(self):
        raw = ("• Digitalisation fund public administration, \n"
               "• Provision of digital end-user devices to schools")
        assert rrf.split_measures(raw) == [
            "Digitalisation fund public administration",
            "Provision of digital end-user devices to schools",
        ]

    def test_person_shaped_row_without_id_is_dropped(self):
        none = rrf.Identity(None, None)
        assert rrf.looks_like_person("Maria Borg", none)
        assert not rrf.looks_like_person("Maria Borg", rrf.Identity(None, "C123"))
        assert not rrf.looks_like_person("Enemalta", none)
        assert not rrf.looks_like_person("Malta Council", none)
        assert not rrf.looks_like_person("DIRECTION DE L'IMMOBILIER DE L'ETAT", none)


class TestParse:
    def test_rows_sharing_an_id_fold_into_one_recipient(self):
        rows = [
            HEADER,
            ("Finland", "KEHA-keskus", "2296962-1", "• Measure A", 27140166, "Desc A"),
            ("Finland", "Uudenmaan ELY", "2296962-1", "• Measure B", 20120951, "Desc B"),
            ("Finland", "Väylävirasto", "1010547-1", "• Measure A", 68788639, "Desc A"),
        ]
        recs = rrf.parse_rows(rows)
        assert len(recs) == 2
        keha = recs[0]
        assert keha.names == ["KEHA-keskus", "Uudenmaan ELY"]
        assert keha.amount_eur == 27140166 + 20120951
        assert keha.measures == ["Measure A", "Measure B"]
        assert keha.rows == 2
        assert rrf.disclosure_id(keha) == "FIN:VAT:FI22969621"

    def test_unknown_country_and_persons_are_counted_not_loaded(self):
        stats = rrf.ParseStats()
        recs = rrf.parse_rows([
            HEADER,
            ("Atlantis", "Poseidon SA", "123456", "", 1.0, ""),
            ("Malta", "Maria Borg", "1", "", 5.0, ""),
            ("Malta", "Enemalta", "1", "", 28397870.47, ""),
        ], stats)
        assert [r.name for r in recs] == ["Enemalta"]
        assert recs[0].key == "NAME:ENEMALTA"
        assert (stats.rows, stats.unknown_country, stats.persons) == (3, 1, 1)

    def test_missing_column_fails_loudly(self):
        with pytest.raises(ValueError, match="identification"):
            rrf.parse_rows([("Country", "Recipient", "Amounts (€)")])

    def test_the_shipped_export_covers_every_member_state(self):
        path = rrf.latest_export()
        assert rrf.snapshot_date_of(path) == "2026-11-22"
        stats = rrf.ParseStats()
        recs = rrf.parse_rows(rrf.read_xlsx(path), stats)
        assert stats.rows == 2706
        assert len({r.alpha3 for r in recs}) == 27
        assert len(recs) == 2678
        assert round(sum(r.amount_eur for r in recs) / 1e9, 1) == 182.5
        assert stats.persons == stats.unknown_country == stats.no_amount == 0


def _rec(alpha3="PRT", name="INFRAESTRUTURAS DE PORTUGAL, S.A.", vat="PT503933813",
         national=None):
    rec = rrf.Recipient(alpha3=alpha3, country="Portugal",
                        identity=rrf.Identity(vat, national))
    rec.add(name=name, raw_id=vat or national or "", measures=["Rail"], description="D",
            amount=446478987.28)
    return rec


def _result(hint, match=None, candidates=()):
    return ResolveResult(hint=hint, match=match, candidates=list(candidates),
                         normalised_country="PRT")


def _match(gid, tier="vat", conf=1.0):
    return ResolveMatch(gmr_id=gid, name="n", country="PRT", lei=None, tier=tier,
                        confidence=conf)


class TestResolve:
    def test_matched_company_is_reused(self):
        res = rrf.resolve_recipient(_rec(), resolver=lambda **_: _result(
            "matched", _match("11111111-1111-1111-1111-111111111111")))
        assert (res.gmr_id, res.tier, res.created) == \
            ("11111111-1111-1111-1111-111111111111", "vat", False)

    def test_exact_twins_resolve_to_the_lei_bearing_one(self):
        twin = ResolveMatch(gmr_id="ted", name="n", country="PRT", lei=None,
                            tier="name_country", confidence=0.95)
        gleif = ResolveMatch(gmr_id="gleif", name="N", country="PRT", lei="254900STKO40ZP80Z504",
                             tier="name_country", confidence=0.95)
        res = rrf.resolve_recipient(_rec(), resolver=lambda **_: _result(
            "ambiguous", candidates=[twin, gleif]))
        assert (res.gmr_id, res.tier, res.created) == ("gleif", "name_country_twins", False)

    def test_fuzzy_candidates_are_never_taken(self):
        res = rrf.resolve_recipient(_rec(), resolver=lambda **_: _result(
            "ambiguous", candidates=[_match("a", "fuzzy", 0.94), _match("b", "fuzzy", 0.6)]))
        assert res.created and res.gmr_id == gmr_id.from_vat("PRT", "PT503933813")

    def test_minting_order_is_vat_then_national_id_then_name(self):
        def nothing(**_):
            return _result("no_match")
        assert rrf.resolve_recipient(_rec(), resolver=nothing).tier == "new_vat"
        by_id = rrf.resolve_recipient(_rec("AUT", "ÖBB", None, "R009Y677W"), resolver=nothing)
        assert (by_id.tier, by_id.gmr_id) == \
            ("new_national_id", gmr_id.from_national_id("AUT", "R009Y677W"))
        by_name = rrf.resolve_recipient(_rec("MLT", "Enemalta", None, None), resolver=nothing)
        assert (by_name.tier, by_name.gmr_id) == ("new_name", gmr_id.from_name("MLT", "Enemalta"))

    def test_unreachable_resolver_is_marked(self):
        assert rrf.resolve_recipient(_rec(), resolver=lambda **_: None).tier == \
            "new_vat_unresolved"


class TestEmit:
    def test_plans_link_each_member_state_to_the_fund(self):
        emit = MagicMock()
        assert rrf.emit_plans(emit, [_rec(), _rec("AUT", "x", None, "R1")]) == 2
        kinds = [c.args[0] for c in emit.upsert.call_args_list]
        assert kinds == ["UpsertTaxonomyCode"] + ["UpsertTaxonomyCode", "UpsertRelationship"] * 2
        for call in emit.upsert.call_args_list:
            validate(call.args[0], 1, call.kwargs["payload"])
        link = emit.upsert.call_args_list[-1].kwargs["payload"]
        assert link["predicate"] == "FINANCED_BY"
        assert link["dst_iri"].endswith(f"Fund/{rrf.fund_code()}")

    def test_only_new_companies_get_an_upsert_and_every_payload_validates(self):
        emit = MagicMock()
        recs = [_rec(), _rec("AUT", "ÖBB-Infrastruktur Aktiengesellschaft", None, "R009Y677W")]
        resolved = [rrf.Resolved("11111111-1111-1111-1111-111111111111", "vat", False),
                    rrf.Resolved(gmr_id.from_national_id("AUT", "R009Y677W"), "new_national_id",
                                 True)]
        summary = rrf.emit_recipients(emit, recs, resolved, "2026-11-22")
        assert summary == {"companies_created": 1, "disclosures": 2}
        calls = emit.upsert.call_args_list
        assert [c.args[0] for c in calls] == \
            ["UpsertDisclosure", "UpsertCompany", "UpsertDisclosure"]
        for call in calls:
            validate(call.args[0], 1, call.kwargs["payload"])
        first = calls[0].kwargs["payload"]
        assert first["system"] == "eu-rrf"
        assert first["disclosure_id"] == "PRT:VAT:PT503933813"
        assert first["company_gmr_id"] == "11111111-1111-1111-1111-111111111111"
        assert first["filed_date"] == "2026-11-22"
        assert first["details"]["amount_eur"] == 446478987.28
        assert first["details"]["programme_code"] == rrf.plan_code("PRT")
        assert calls[0].kwargs["iri"].endswith("EuRrfDisclosure/PRT%3AVAT%3APT503933813")
        company = calls[1].kwargs["payload"]
        assert company["name"] == "ÖBB-Infrastruktur Aktiengesellschaft"
        assert company["country"] == "AUT"
        assert "vat" not in company


def test_main_refuses_to_mint_blind_when_the_consolidator_never_answers(monkeypatch):
    monkeypatch.setattr(rrf, "resolve_recipient",
                        lambda rec, **_: rrf.Resolved("x", "new_vat_unresolved", True))
    with pytest.raises(SystemExit):
        rrf.main([])


def test_dry_run_emits_nothing(monkeypatch):
    monkeypatch.setattr(rrf, "resolve_recipient",
                        lambda rec, **_: rrf.Resolved("x", "vat", False))
    monkeypatch.setitem(__import__("sys").modules, "fontem_events",
                        SimpleNamespace(EventLog=None))  # would fail if touched
    rrf.main(["--dry-run"])
