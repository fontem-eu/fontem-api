"""Sanity checks on the bundled SEED_DATASETS list."""
from __future__ import annotations

# pylint: disable=missing-function-docstring,redefined-outer-name

import pytest

from src.catalogue_search.index import CatalogueIndex, dataset_entry
from src.catalogue_search.thesaurus import load
from src.stats_etl.datasets import HEADLINES, OWN_JOB_SOURCES, SEED_DATASETS, find
from src.stats_etl.ecb_source import ECB_DATASETS
from src.stats_etl.oecd_source import OECD_DATASETS
from src.stats_etl.taxobs_source import TAXOBS_DATASETS
from src.stats_etl.undp_source import UNDP_DATASETS
from src.stats_etl.wid_source import WID_DATASETS


def test_seed_size_and_uniqueness():
    """The plan calls for 26 datasets — make sure we shipped them all and
    nobody accidentally duplicated a code."""
    assert len(SEED_DATASETS) >= 26
    codes = [d.code for d in SEED_DATASETS]
    assert len(codes) == len(set(codes)), \
        f"duplicate dataset codes: {set(c for c in codes if codes.count(c) > 1)}"


def test_seed_themes_cover_expected_buckets():
    """Plan-level promise: population, economy, labour, education, health,
    rd, social, digital, tourism, transport, geometry — plus migration
    and crime once they were added."""
    themes = {d.theme for d in SEED_DATASETS}
    expected = {"population", "health", "economy", "labour", "education",
                "rd", "social", "digital", "tourism", "transport", "geometry",
                "migration", "crime", "housing", "children"}
    missing = expected - themes
    assert not missing, f"themes missing from seed: {missing}"


def test_every_seed_has_nuts_levels():
    for d in SEED_DATASETS:
        assert d.nuts_levels, f"{d.code}: empty nuts_levels"
        assert all(0 <= lvl <= 3 for lvl in d.nuts_levels), \
            f"{d.code}: invalid nuts_levels {d.nuts_levels}"


def test_every_seed_has_a_source_the_loader_has_a_client_for():
    assert {d.source for d in SEED_DATASETS} <= {"eurostat", "wid", "ecb",
                                                 "oecd", "taxobs", "undp"}


def test_public_finance_inputs_are_country_level_seeds():
    """What a tax scenario divides by: government spending and revenue, GDP,
    household balance sheets and prices, by country."""
    for code in ("gov_10a_main", "gov_10a_exp", "gov_10a_taxag", "nama_10_gdp",
                 "nasa_10_f_bs", "nama_10_nfa_bs", "prc_hicp_aind"):
        d = find(code)
        assert d is not None, code
        assert d.source == "eurostat", code
        assert d.nuts_levels == [0], code


def test_oecd_and_tax_observatory_seeds_match_their_sources_and_credit_them():
    oecd = [d for d in SEED_DATASETS if d.source == "oecd"]
    taxobs = [d for d in SEED_DATASETS if d.source == "taxobs"]
    assert {d.code for d in oecd} == set(OECD_DATASETS)
    assert {d.code for d in taxobs} == set(TAXOBS_DATASETS)
    for d in oecd:
        assert "Source: OECD" in (d.notes or "")
        assert "CC BY 4.0" in (d.notes or "")
    for d in taxobs:
        assert "EU Tax Observatory" in (d.notes or "")
        assert d.nuts_levels == [0]



def test_undp_seeds_match_the_source_and_credit_it():
    undp = [d for d in SEED_DATASETS if d.source == "undp"]
    assert {d.code for d in undp} == set(UNDP_DATASETS)
    for d in undp:
        assert "Source: UNDP" in (d.notes or "")
        assert "3.0 IGO" in (d.notes or "")
        assert d.nuts_levels == [0]

def test_every_source_with_its_own_job_has_seeds_and_a_job_name():
    sources = {d.source for d in SEED_DATASETS}
    for source, job in OWN_JOB_SOURCES.items():
        assert source in sources, source
        assert job.startswith("etl-"), source


def test_every_ecb_seed_is_an_ecb_dataset_credited_to_the_ecb():
    ecb = [d for d in SEED_DATASETS if d.source == "ecb"]
    assert {d.code for d in ecb} == set(ECB_DATASETS)
    for d in ecb:
        assert d.source_url.startswith("https://data.ecb.europa.eu/data/datasets/")
        assert "Source: ECB statistics" in (d.notes or "")


def test_every_eurostat_seed_points_at_its_bulk_file():
    for d in (d for d in SEED_DATASETS if d.source == "eurostat"):
        assert d.source_url.startswith("https://ec.europa.eu/")
        assert d.code.upper() in d.source_url


def test_every_wid_seed_is_a_wid_dataset_credited_to_wid():
    wid = [d for d in SEED_DATASETS if d.source == "wid"]
    assert {d.code for d in wid} == set(WID_DATASETS)
    for d in wid:
        assert d.source_url == "https://wid.world/bulk_download/"
        assert "WID.world" in (d.notes or "")
        assert d.nuts_levels == [0]


def test_housing_answers_price_trends_and_where_housing_weighs():
    """"How have housing costs moved in countries x, y, z" needs a house
    price series by year and by quarter; "where does housing weigh on
    people" needs a regional series. The quarterly series must be declared
    quarterly: the stale check and the Atlas period labels read time_unit
    and update_freq, so a quarterly series filed as yearly would be synced
    once a year and its quarters shown as years."""
    housing = {d.code: d for d in SEED_DATASETS if d.theme == "housing"}
    assert {"prc_hpi_a", "prc_hpi_q"} <= housing.keys()
    assert housing["prc_hpi_a"].time_unit == "year"
    assert (housing["prc_hpi_q"].time_unit,
            housing["prc_hpi_q"].update_freq) == ("quarter", "3 months")
    assert any(max(d.nuts_levels) >= 2 for d in housing.values()), \
        "no regional housing series"
    for d in housing.values():
        assert d.source == "eurostat", d.code
        assert d.notes, d.code


def test_find_returns_known_dataset():
    d = find("demo_r_pjangrp3")
    assert d is not None
    assert d.theme == "population"


def test_find_returns_none_for_unknown():
    assert find("not_a_real_code") is None


def test_eu_gbv_survey_datasets_present_and_country_level():
    """The EU-GBV survey pair is what lets an analyst separate violence
    that HAPPENED from violence that got RECORDED — crim_off_cat alone
    cannot, since its cross-country level tracks legal definitions and
    counting rules. Country-level only; Eurostat publishes no NUTS
    breakdown for the survey."""
    for code in ("gbv_vtp_perp", "gbv_vtp_rp"):
        d = find(code)
        assert d is not None, f"{code} missing from the seed catalog"
        assert d.theme == "crime", f"{code}: expected the crime theme"
        assert d.nuts_levels == [0], f"{code}: survey is country-level only"
        assert d.enabled


def test_eu_gbv_datasets_warn_they_are_a_single_wave():
    """One 2021 wave and a subset of Member States. The notes must say so:
    differencing these against the 2014 FRA survey looks like a trend and
    is not one — the instruments differ. Losing this caveat is how a
    cross-section silently becomes a time series in someone's chart."""
    for code in ("gbv_vtp_perp", "gbv_vtp_rp"):
        notes = (find(code).notes or "").lower()
        assert "2021" in notes, f"{code}: notes must name the wave"
        assert "subset" in notes, f"{code}: notes must flag partial country coverage"


def test_children_seeds_answer_then_and_now():
    """The children theme (2026-11-20): each question has a series that
    reaches back at least 20 years, next to its current definition where
    Eurostat redefined it, and every seed is a Eurostat dataset by country
    except the two regional maps."""
    children = {d.code: d for d in SEED_DATASETS if d.theme == "children"}
    for code in (
            # poverty and deprivation: the 2030 measure, and the 2020 one
            # that reaches back before 2015
            "ilc_peps01n", "ilc_peps01", "ilc_mdsd11", "ilc_mddd11",
            "ilc_li02", "ilc_li10", "lfsi_jhh_a",
            # childcare and school
            "ilc_caindformal", "educ_uoe_enra10", "educ_uoe_enra21",
            "educ_outc_pisa", "edat_lfse_14", "lfsi_neet_a",
            # health and safety
            "demo_minfind", "ilc_hch14a", "tran_sf_roadus", "crim_hom_vage",
            # spending on families
            "spr_exp_ffa"):
        assert code in children, code
    for d in children.values():
        assert d.source == "eurostat", d.code
        assert d.notes, f"{d.code}: say what its codes mean"
        regional = d.code in ("edat_lfse_16", "educ_uoe_enra22")
        assert d.nuts_levels == ([2] if regional else [0]), d.code


def test_every_headline_names_a_seeded_dataset_and_whole_codes():
    """A headline for a code that is not seeded, or with an empty code,
    would open the Atlas on nothing. (Each was checked against the
    Eurostat files when written: the slice exists.)"""
    for code, slice_ in HEADLINES.items():
        assert find(code) is not None, code
        assert slice_, code
        assert all(k and v for k, v in slice_.items()), code
    assert HEADLINES["ilc_peps01n"]["age"] == "Y_LT18"


@pytest.fixture(scope="module")
def described():
    """The catalogue search over the seeds as they are described, before any
    load brings their breakdowns: the words a question uses must be there."""
    return CatalogueIndex([dataset_entry({"code": d.code, "label": d.label, "theme": d.theme,
                                          "notes": d.notes}) for d in SEED_DATASETS], load())


@pytest.mark.parametrize("question, answer", [
    ("inflation in October 2022", "prc_hicp_minr"),
    ("youth unemployment", "une_rt_m"),
    ("government debt", "gov_10dd_edpt1"),
    ("borrowing costs of Italy", "irt_lt_mcby_m"),
    ("minimum wage", "earn_mw_cur"),
    ("gender pay gap", "earn_gr_gpgr2"),
    ("job vacancies", "jvs_q_r21"),
    ("energy poverty", "ilc_mdes01"),
    ("greenhouse gas emissions", "env_air_gge"),
    ("renewable energy", "nrg_ind_ren"),
    ("gas imports from Russia", "nrg_ti_gas"),
    ("electricity prices for households", "nrg_pc_204"),
    ("electricity from coal", "nrg_bal_peh"),
    ("Ukrainian refugees under temporary protection", "migr_asytpspop"),
    ("migrants returned after an order to leave", "migr_eirtn"),
    ("farmers income", "aact_eaa06"),
    ("farm subsidies", "aact_eaa01"),
    ("people with diabetes", "hlth_ehis_cd1e"),
])
def test_the_figures_debates_cite_are_found_by_the_words_of_a_question(described, question,
                                                                         answer):
    """Questions fact checks of Parliament speeches could not answer
    (December 2026): each finds the data set that now holds the answer."""
    assert described.search(question, 1)["results"][0]["id"] == answer
