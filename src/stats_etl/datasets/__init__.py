"""Bundled dataset definitions.

The catalog table (`fontem_stats.dataset`) is the runtime source of
truth, but bootstrapping a fresh database needs *something* to insert
the first time. This module is that something: a curated
seed grouped by theme, mirroring the analysis in
docs/eurostat-stats-store.md.
"""
from __future__ import annotations

from ..db import Dataset

WID_BULK_PAGE = "https://wid.world/bulk_download/"

#: The update frequency of every yearly dataset.
YEARLY = "1 year"
HALF_YEARLY = "6 months"
QUARTERLY = "3 months"
MONTHLY = "1 month"

EUROSTAT_BULK = (
    "https://ec.europa.eu/eurostat/api/dissemination/sdmx/2.1/data/{code}/"
    "?format=TSV&compressed=true"
)


# Convenience factory used once per Eurostat dataset row in the catalog.
# One positional per Dataset schema field — collapsing into a kwargs dict
# erases the documented order the catalog rows below read with.
def _ds(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    code: str,
    label: str,
    theme: str,
    nuts_levels: list[int],
    update_freq: str = YEARLY,
    time_unit: str = "year",
    notes: str | None = None,
) -> Dataset:
    return Dataset(
        code=code,
        label=label,
        theme=theme,
        source="eurostat",
        source_url=EUROSTAT_BULK.format(code=code.upper()),
        nuts_levels=nuts_levels,
        # dim_ids/dim_sizes filled in at sync time from upstream metadata;
        # the seed leaves them empty and the first successful sync writes
        # the actual structure back.
        dim_ids=[],
        dim_sizes=[],
        time_unit=time_unit,
        update_freq=update_freq,
        enabled=True,
        notes=notes,
    )


WID_ATTRIBUTION = (
    "Source: World Inequality Database (WID.world), https://wid.world. "
    "WID publishes no licence for its data; credit WID.world wherever "
    "these figures are shown.")


def _wid(code: str, label: str, notes: str) -> Dataset:
    """A WID.world dataset (src/stats_etl/wid_source.py): EU-27 countries,
    yearly, refreshed when WID publishes a release (about once a year)."""
    return Dataset(
        code=code,
        label=label,
        theme="wealth",
        source="wid",
        source_url=WID_BULK_PAGE,
        nuts_levels=[0],
        dim_ids=[],
        dim_sizes=[],
        time_unit="year",
        update_freq=YEARLY,
        enabled=True,
        notes=f"{notes} {WID_ATTRIBUTION}",
    )


ECB_ATTRIBUTION = (
    "Source: ECB statistics (ECB Data Portal, https://data.ecb.europa.eu). "
    "Reusable free of charge, commercially too, citing the source and "
    "without modifying the statistics.")


def _ecb(code: str, label: str, flow: str, notes: str) -> Dataset:
    """An ECB Data Portal dataset (src/stats_etl/ecb_source.py):
    member states, quarterly."""
    return Dataset(
        code=code,
        label=label,
        theme="wealth",
        source="ecb",
        source_url=f"https://data.ecb.europa.eu/data/datasets/{flow}",
        nuts_levels=[0],
        dim_ids=[],
        dim_sizes=[],
        time_unit="quarter",
        update_freq=QUARTERLY,
        enabled=True,
        notes=f"{notes} {ECB_ATTRIBUTION}",
    )


OECD_ATTRIBUTION = (
    "Source: OECD (2026), Global Revenue Statistics Database, "
    "https://data-explorer.oecd.org. CC BY 4.0 (the OECD's open-by-default "
    "policy).")


def _oecd(code: str, label: str, notes: str) -> Dataset:
    """An OECD Data Explorer dataset (src/stats_etl/oecd_source.py):
    NUTS-0 countries, yearly. Synced by its own CronJob (etl-oecd-tax-revenue)."""
    return Dataset(
        code=code,
        label=label,
        theme="tax",
        source="oecd",
        source_url="https://data-explorer.oecd.org/vis?df[ds]=dsDisseminateFinalDMZ"
                   "&df[id]=DSD_REV_COMP_GLOBAL%40DF_RSGLOBAL&df[ag]=OECD.CTP.TPS",
        nuts_levels=[0],
        dim_ids=[],
        dim_sizes=[],
        time_unit="year",
        update_freq=YEARLY,
        enabled=True,
        notes=f"{notes} {OECD_ATTRIBUTION}",
    )


TAXOBS_ATTRIBUTION = (
    "Source: EU Tax Observatory, Atlas of the Offshore World, "
    "https://atlas-offshore-world.org. It publishes no licence for its data "
    "and asks to be cited; credit it wherever these figures are shown.")


def _taxobs(code: str, label: str, theme: str, citation: str,
            notes: str) -> Dataset:
    """An EU Tax Observatory dataset (src/stats_etl/taxobs_source.py):
    NUTS-0 countries, yearly. Synced by its own CronJob (etl-tax-observatory)."""
    return Dataset(
        code=code,
        label=label,
        theme=theme,
        source="taxobs",
        source_url="https://atlas-offshore-world.org/download-data",
        nuts_levels=[0],
        dim_ids=[],
        dim_sizes=[],
        time_unit="year",
        update_freq=YEARLY,
        enabled=True,
        notes=f"{notes} {citation} {TAXOBS_ATTRIBUTION}",
    )


UNDP_ATTRIBUTION = (
    "Source: UNDP (United Nations Development Programme), Human Development "
    "Report Office, https://hdr.undp.org/data-center. Creative Commons "
    "Attribution 3.0 IGO: credit UNDP wherever these figures are shown.")


def _undp(code: str, label: str, notes: str) -> Dataset:
    """A UNDP Human Development Report dataset (src/stats_etl/undp_source.py):
    NUTS-0 countries, yearly, refreshed when a report is published (about
    once a year) by the stats sync."""
    return Dataset(
        code=code,
        label=label,
        theme="economy",
        source="undp",
        source_url="https://hdr.undp.org/data-center/documentation-and-downloads",
        nuts_levels=[0],
        dim_ids=[],
        dim_sizes=[],
        time_unit="year",
        update_freq=YEARLY,
        enabled=True,
        notes=f"{notes} {UNDP_ATTRIBUTION}",
    )


#: Sources synced by a CronJob of their own (deployment-etl,
#: cronjob-stats-sources.yaml), so each has an events.etl_run record, a
#: freshness monitor and a DQ cadence. The stats sync's --all and
#: --stale-after leave them out, so two jobs never load one dataset at once.
OWN_JOB_SOURCES: dict[str, str] = {
    "oecd": "etl-oecd-tax-revenue",
    "taxobs": "etl-tax-observatory",
}


# Curated set of NUTS-keyed numeric datasets — see docs/eurostat-
# stats-store.md for the rationale + sizing.
SEED_DATASETS: list[Dataset] = [
    # ── Population & demography (NUTS-3) ────────────────────────
    _ds("demo_r_pjangrp3", "Population × age × sex × NUTS-3",
        "population", [2, 3]),
    _ds("demo_r_pjanaggr3", "Population aggregates × NUTS-3 (broad age)",
        "population", [2, 3]),
    _ds("demo_r_d3dens", "Population density × NUTS-3",
        "population", [2, 3]),
    _ds("demo_r_gind3", "Demographic balance + crude rates × NUTS-3",
        "population", [2, 3]),
    _ds("demo_r_births", "Live births × NUTS-3",
        "population", [2, 3]),
    _ds("demo_r_magec3", "Deaths × age × sex × NUTS-3",
        "population", [2, 3]),
    _ds("demo_r_mwk3_t", "Weekly deaths × NUTS-3 (excess-mortality data)",
        "population", [2, 3], update_freq="1 week", time_unit="week"),
    _ds("demo_r_minfind", "Infant mortality × NUTS-2",
        "population", [2]),
    _ds("demo_pjanind", "Population structure indicators",
        "population", [0],
        notes="From 1960. indic_de PC_Y0_17 / PC_Y0_14 share of children "
              "(%), PC_Y65_MAX share aged 65+, YOUNGDEP1 young-age "
              "dependency ratio, OLDDEP1 old-age, MEDAGEPOP median age, ..."),
    _ds("demo_find", "Fertility indicators",
        "population", [0],
        notes="From 1960. indic_de TOTFERRT total fertility rate, AGEMOTH "
              "mean age of women at childbirth (AGEMOTH1 first child), "
              "NMARPCT share of live births outside marriage (%), ..."),

    # ── Life expectancy & health (NUTS-2) ───────────────────────
    _ds("demo_r_mlifexp", "Life expectancy × age × sex × NUTS-2",
        "health", [2]),
    _ds("hlth_cd_acdr2", "Causes of death × NUTS-2 (3-y averages)",
        "health", [2], notes="3-year rolling average"),
    _ds("hlth_rs_bdsrg", "Hospital beds × NUTS-2 (frozen 2016)",
        "health", [2], notes="historical only — series ends 2016"),

    # ── Economy (NUTS-2 + NUTS-3) ───────────────────────────────
    _ds("nama_10r_3gdp", "GDP × NUTS-3",
        "economy", [2, 3]),
    _ds("nama_10r_3gva", "Gross value added × NUTS-3",
        "economy", [2, 3]),
    _ds("nama_10r_3popgdp", "Population for regional GDP × NUTS-3",
        "economy", [2, 3]),
    _ds("nama_10r_2gdp", "GDP × NUTS-2",
        "economy", [2]),
    _ds("nama_10r_2hhinc", "Household disposable income × NUTS-2",
        "economy", [2]),

    # ── Labour market (NUTS-2) ──────────────────────────────────
    _ds("lfst_r_lfu3rt", "Unemployment rate × education × NUTS-2",
        "labour", [2]),
    _ds("lfst_r_lfp2act", "Labour force × NUTS-2",
        "labour", [2]),
    _ds("lfst_r_lfe2en2", "Employment × NACE × NUTS-2",
        "labour", [2]),

    # ── Education & R&D (NUTS-2) ────────────────────────────────
    _ds("edat_lfse_04", "Population by educational attainment × NUTS-2",
        "education", [2]),
    _ds("rd_e_gerdreg", "R&D expenditure (% GDP) × NUTS-2",
        "rd", [2],
        notes="Research and development spending (GERD) by who does it: "
              "sectperf BES business, GOV government, HES universities, PNP "
              "private non-profit, TOTAL; unit PC_GDP, MIO_EUR, EUR_HAB."),
    _ds("rd_p_persreg", "R&D personnel × NUTS-2",
        "rd", [2]),
    _ds("htec_emp_reg2", "High-tech employment × NUTS-2",
        "rd", [2]),

    # ── Social, mobility, geometry ──────────────────────────────
    _ds("ilc_li41", "At-risk-of-poverty rate × NUTS-2",
        "social", [2]),
    _ds("isoc_r_iuse_i", "Internet users × NUTS-2",
        "digital", [2]),
    _ds("tour_occ_nin2", "Nights at tourist accommodation × NUTS-3",
        "tourism", [2, 3]),
    _ds("tran_r_vehst", "Stock of vehicles × NUTS-2",
        "transport", [2]),
    _ds("reg_area3", "NUTS-3 area km² (one-off)",
        "geometry", [2, 3], update_freq="10 years",
        notes="static; updates only at NUTS revisions"),

    # ── Migration (NUTS-0) ──────────────────────────────────────
    # Eurostat migration data is country-level only; sub-national
    # detail isn't published in this dataset family. We pin to [0]
    # so the Atlas picker constrains the level toggle accordingly.
    # `migr_asyappctzm` is the monthly applicant series — by far the
    # most timely public European migration data, ~6-week lag.
    _ds("migr_imm1ctz", "Immigration × age × sex × citizenship",
        "migration", [0]),
    _ds("migr_imm8", "Immigration × broad group of citizenship",
        "migration", [0]),
    _ds("migr_emi1ctz", "Emigration × age × sex × citizenship",
        "migration", [0]),
    _ds("migr_acq", "Acquisitions of citizenship × former citizenship",
        "migration", [0]),
    _ds("migr_pop1ctz", "Population on 1 Jan × citizenship",
        "migration", [0]),
    _ds("migr_pop3ctb", "Population × citizenship × country of birth",
        "migration", [0]),
    _ds("migr_asyappctzm", "Asylum applicants (monthly) × citizenship",
        "migration", [0], update_freq=MONTHLY, time_unit="month"),
    _ds("migr_asydcfsta", "First-instance asylum decisions × citizenship",
        "migration", [0]),

    # ── Crime + justice (NUTS-0) ────────────────────────────────
    # Be cautious comparing across countries — recording rules and
    # offence definitions vary. Eurostat publishes the figures; the
    # platform should surface the methodology footnote alongside.
    _ds("crim_off_cat", "Recorded offences by offence category",
        "crime", [0],
        notes="reporting differs by country; use as a within-country trend"),
    _ds("crim_hom_vrel", "Homicide victims × relationship to perpetrator",
        "crime", [0]),
    _ds("crim_pris_pop", "Prison population × sex",
        "crime", [0]),
    _ds("crim_just_age", "Persons in criminal justice × age",
        "crime", [0]),

    # ── Gender-based violence: SURVEY-measured (NUTS-0) ─────────
    # The EU-GBV survey asks people what happened to them, so these
    # count experience rather than police records. That makes them the
    # missing counterpart to crim_off_cat, whose cross-country level is
    # dominated by legal definitions and counting rules rather than by
    # how much violence occurs: recorded offences measure the recording
    # system, these measure the population.
    #
    # One wave (2021) and a subset of Member States, so they support
    # cross-sectional comparison, NOT a trend. Cite the wave when using
    # them; do not difference them against the 2014 FRA survey, whose
    # instrument differs enough that the change is not interpretable.
    _ds("gbv_vtp_perp",
        "Persons who experienced physical/sexual violence × perpetrator (EU-GBV survey)",
        "crime", [0],
        notes="survey-measured prevalence, not police records; single 2021 wave, "
              "subset of Member States — cross-sectional only, not a time series"),
    _ds("gbv_vtp_rp",
        "Violence victims × who the violence was reported to (EU-GBV survey)",
        "crime", [0],
        notes="share of victims who told police (pers_serv=POLC), a support service "
              "or nobody — the reporting-propensity counterpart to crim_off_cat; "
              "single 2021 wave, subset of Member States"),

    # ── Wealth distribution (NUTS-0, WID.world) ─────────────────
    # The inputs of a wealth-tax scenario (src/analysis): who holds how
    # much, down to the top 0.001%, and the population and prices that
    # turn shares into people and euros. WID's top tail is calibrated to
    # Forbes, so it is not an independent check on rich lists.
    _wid("wid_hweal_dist",
         "Net personal wealth distribution per adult (WID.world)",
         notes="Adults 20+, couples' wealth split equally (WID pop j, age 992). "
               "series: thweal threshold, shweal share (0-1), ahweal average, "
               "bhweal inverted Pareto-Lorenz coefficient; percentile pXpY. "
               "Amounts in local currency at constant prices of WID's base year; "
               "convert with wid_macro."),
    _wid("wid_macro",
         "Adults, household wealth, prices and euro rates (WID.world)",
         notes="npopul adults 20+, mhweal total and ahweal average net personal "
               "wealth, inyixx price index (1 in the base year), xlceux / xlceup "
               "local currency per euro at market rates / PPP."),

    # ── Wealth distribution (NUTS-0, ECB) ───────────────────────
    # Official, survey-based and calibrated to national accounts, but
    # its finest group is the top 5%: the shape below the tail, and the
    # household totals WID's adult-based series can be checked against.
    _ecb("ecb_dwa",
         "Household net wealth by wealth group (ECB distributional wealth accounts)",
         flow="DWA",
         notes="Experimental statistics. Households (S14) in 21 member states, "
               "quarterly from 2009. dwa_grp: D1-D10 deciles, Q1-Q5, B50 bottom "
               "50%, T10 / T5 top 10% / 5% (shares only), housing and working "
               "status groups. instr_asset: NWA net wealth, NUB business wealth, "
               "NUN housing, F* financial instruments. unit_measure: PT share, "
               "EUR amount (x 10^unit_mult), EUR_R_NH per household, EUR_T "
               "threshold, GI Gini."),

    # ── Public finance (NUTS-0, Eurostat) ───────────────────────
    # The denominators of a tax scenario: what a government spends and
    # raises, on what, against GDP and prices. Country level only, with
    # the EU and euro-area aggregates.
    _ds("gov_10a_main",
        "Government revenue, expenditure and main aggregates",
        "government", [0],
        notes="What governments take in and spend, and their budget deficit "
              "or surplus (B9). "
              "sector S13 general government (S1311 central ... S1314 social "
              "security), S1 total economy, S212 EU institutions; na_item TE "
              "total expenditure, TR total revenue, B9 net lending/borrowing, "
              "D2REC taxes on production, D5REC current taxes on income and "
              "wealth, D91REC capital taxes, D61REC social contributions; "
              "unit MIO_EUR, MIO_NAC, PC_GDP."),
    _ds("gov_10a_exp",
        "Government expenditure by function (COFOG)",
        "government", [0],
        notes="Government spending on each function: defence, health, "
              "education, police, social protection and the rest. "
              "cofog99 GF01 general public services ... GF10 social "
              "protection, TOTAL; na_item TE total expenditure and its "
              "transactions; sector S13 and subsectors; unit MIO_EUR, PC_GDP, "
              "PC_TOT."),
    _ds("gov_10a_taxag",
        "Main national accounts tax aggregates",
        "government", [0],
        notes="na_item by ESA 2010 tax category (D2 production and imports, "
              "D5 current taxes on income and wealth, D51 on income, D59A on "
              "capital, D91 capital taxes, D61 social contributions; "
              "D2_D5_D91_D61_M_D995 the total); sector S13_S212, S13 and "
              "subsectors, S212 EU institutions; unit MIO_EUR, MIO_NAC, "
              "PC_GDP, PC_TOT."),
    _ds("nama_10_gdp",
        "GDP and main components (output, expenditure and income)",
        "economy", [0],
        notes="na_item B1GQ GDP, P3 final consumption, P51G gross fixed "
              "capital formation, B2A3G operating surplus and mixed income, "
              "D1 compensation of employees; unit CP_MEUR current prices, "
              "CLV*_MEUR chain-linked volumes, PD*_EUR deflators."),
    _ds("nasa_10_f_bs",
        "Financial balance sheets by sector",
        "wealth", [0],
        notes="Stocks at year end. sector S14_S15 households and NPISH, S11, "
              "S12, S13; finpos ASS assets, LIAB liabilities; na_item F "
              "total, F2 currency and deposits, F3 debt securities, F5 "
              "equity and fund shares, F6 insurance and pensions, BF90 net "
              "financial worth; co_nco CO consolidated / NCO; unit MIO_EUR, "
              "MIO_NAC, PC_GDP."),
    _ds("nama_10_nfa_bs",
        "Balance sheets for non-financial assets",
        "wealth", [0],
        notes="Stocks at year end. sector S14_S15 households, S11, S13, S1 "
              "total economy; asset10 N1N fixed assets, N111N dwellings, "
              "N2N land and other non-produced assets; unit CP_MEUR, CP_MNAC. "
              "Several member states publish no land values."),
    _ds("prc_hicp_aind",
        "HICP: annual average index and rate of change",
        "prices", [0],
        notes="Consumer price inflation as the EU measures it, all items and "
              "by what households buy (food, energy, rents, transport...). "
              "coicop CP00 all items and its divisions; unit INX_A_AVG "
              "annual average index, RCH_A_AVG annual average rate of "
              "change (%)."),

    # ── Housing (NUTS-0; cost burden NUTS-2, vacancy NUTS-3) ────
    # What homes cost and what that costs people: prices (nominal,
    # quarterly, deflated, against income), the share of income spent on
    # housing, who owns and who rents, crowding and arrears, how much gets
    # built, and how many dwellings stand empty. Rents as a price are in
    # prc_hicp_aind (coicop CP041 actual rentals for housing). Eurostat's
    # city rent survey (prc_colc_rents) is keyed by city, not NUTS, so the
    # loader cannot place it.
    _ds("prc_hpi_a", "House price index (annual)",
        "housing", [0],
        notes="Nominal. purchase TOTAL all dwellings, DW_NEW newly built, "
              "DW_EXST existing; unit I15_A_AVG / I25_A_AVG annual average "
              "index (2015 = 100 / 2025 = 100), RCH_A_AVG annual average rate "
              "of change (%). tipsho10 is the deflated index."),
    _ds("prc_hpi_q", "House price index (quarterly)",
        "housing", [0], update_freq=QUARTERLY, time_unit="quarter",
        notes="Nominal, quarterly from 2005. purchase TOTAL, DW_NEW, DW_EXST; "
              "unit I15_Q / I25_Q quarterly index (2015 = 100 / 2025 = 100), "
              "RCH_Q change on the previous quarter, RCH_A change on the same "
              "quarter a year earlier (%)."),
    _ds("tipsho10", "House price index, deflated (annual)",
        "housing", [0],
        notes="House prices net of inflation. unit I15_A_AVG index "
              "2015 = 100, RCH_A_AVG annual rate of change (%). EU member "
              "states only."),
    _ds("tipsho60", "Standardised house price-to-income ratio",
        "housing", [0],
        notes="House prices relative to income. unit PTIR_I25 index "
              "2025 = 100, PTIR_LT_AVG relative to the country's long-term "
              "average, RCH_A_AVG annual rate of change (%). Both are indices: "
              "compare a country with its own past, not one country's level "
              "with another's."),
    _ds("ilc_lvho07a", "Housing cost overburden rate × age × sex × poverty",
        "housing", [0],
        notes="EU-SILC. Share of people living in households whose total "
              "housing costs exceed 40% of disposable income (%). rskpovth "
              "TOTAL, B_60 below / A_60 above the poverty threshold; age; sex."),
    _ds("ilc_lvho07_r", "Housing cost overburden rate × NUTS-2",
        "housing", [2],
        notes="EU-SILC, regional, from 2021. Same measure as ilc_lvho07a (%), "
              "total population only; countries and NUTS-1 regions included."),
    _ds("ilc_mded01", "Share of housing costs in disposable household income",
        "housing", [0],
        notes="EU-SILC, %. hhcomp household type (TOTAL, A1 single person, "
              "A2_DCH1 two adults with one dependent child, ...); rskpovth "
              "TOTAL, B_60 below / A_60 above the poverty threshold."),
    _ds("ilc_lvho02", "Population by tenure status × household type × income",
        "housing", [0],
        notes="EU-SILC, % of population. tenure OWN owner (OWN_L with a "
              "mortgage or loan, OWN_NL without), RENT tenant (RENT_MKT at "
              "market price, RENT_FR reduced price or free); hhcomp; rskpovth."),
    _ds("ilc_lvho05a", "Overcrowding rate × age × sex × poverty",
        "housing", [0],
        notes="EU-SILC, % of population living in an overcrowded household "
              "(fewer rooms than Eurostat's minimum for its size). rskpovth; "
              "age; sex."),
    _ds("ilc_mdes06", "Arrears on mortgage or rent payments",
        "housing", [0],
        notes="EU-SILC, % of population in households behind on mortgage or "
              "rent payments in the last 12 months. hhcomp; rskpovth."),
    _ds("sts_cobp_a", "Building permits (annual)",
        "housing", [0],
        notes="indic_bt BPRM_DW number of dwellings, BPRM_SQM m2 of useful "
              "floor area; cpa2_1 CPA_F41001 residential buildings "
              "(CPA_F410011 one-dwelling, CPA_F410012_410013 two or more), "
              "CPA_F41002 non-residential, CPA_F41001_41002 all buildings; "
              "unit THS thousand, MIO_M2 million m2, I15 / I21 index (2015 / "
              "2021 = 100), PCH_SM change on the previous year (%). Annual "
              "from 1992."),
    _ds("cens_21dwob_r3", "Dwellings by occupancy status × NUTS-3 (2021 census)",
        "housing", [2, 3], update_freq="10 years",
        notes="One census, 2021: a snapshot, not a series. housing DW "
              "conventional dwellings, DW_OC occupied, DW_NOC unoccupied "
              "(vacant, second or seasonal homes), UNK unknown; building TOTAL, RES "
              "residential (RES1 one-dwelling, RES2 two-dwelling, RES_GE3 "
              "three or more), NRES non-residential; unit NR number."),

    # ── Children (NUTS-0; early leavers and pre-school NUTS-2) ───
    # Are children better off than 10 or 20 years ago: poverty and
    # deprivation, childcare and school, health and safety, and what
    # governments spend on families. Most are EU-SILC or LFS shares
    # with a child age band. Read the series breaks: the EU-SILC
    # poverty and deprivation measures were redefined for the 2030
    # targets, so the EU 2020 versions (ilc_peps01, ilc_mddd11, to
    # 2020) carry the years before 2015, and Eurostat flags breaks
    # (b), estimates (e) and definition differences (d) per value.
    _ds("ilc_peps01n", "Children at risk of poverty or social exclusion × age × sex",
        "children", [0],
        notes="EU-SILC, EU 2030 definition, from 2015. unit PC % of the age "
              "group, THS_PER thousand persons; age Y_LT18 children, Y_LT6, "
              "Y6-11, Y12-17, Y_LT16, also adult bands and TOTAL."),
    _ds("ilc_peps01", "Children at risk of poverty or social exclusion (EU 2020 definition)",
        "children", [0],
        notes="EU-SILC, EU 2020 definition, 2003-2020; discontinued, kept for "
              "the years before ilc_peps01n. Same age bands and units; "
              "THS_CD08 change since 2008 (thousand persons)."),
    _ds("ilc_li02", "At-risk-of-poverty rate × age × sex",
        "children", [0],
        notes="EU-SILC (ECHP before 2003). rskpovth B_60 below 60% of the "
              "national median income (the headline), B_40/B_50/B_70 other "
              "thresholds, A_* above; statinfo MED_EI threshold on median "
              "income; unit PC %, THS_PER thousand persons; age Y_LT18, Y_LT6, "
              "Y6-11, Y12-17, Y_LT16, ... TOTAL; sex."),
    _ds("ilc_li10", "At-risk-of-poverty rate before social transfers × age × sex",
        "children", [0],
        notes="EU-SILC. As ilc_li02 but on income before social transfers "
              "(pensions counted as income): the gap to ilc_li02 is what "
              "benefits do for child poverty. rskpovth B_60; age Y_LT18, "
              "Y_LT16, TOTAL, ...; unit PC."),
    _ds("ilc_mdsd11", "Severe material and social deprivation × age × sex",
        "children", [0],
        notes="EU-SILC, EU 2030 definition, from 2015: lacking at least 7 of "
              "13 items people can afford. unit PC, THS_PER; age Y_LT18, "
              "Y_LT6, Y6-11, Y12-17, Y_LT16, TOTAL, ...; sex."),
    _ds("ilc_mddd11", "Severe material deprivation × age × sex (EU 2020 definition)",
        "children", [0],
        notes="EU-SILC, 2003-2020; discontinued: lacking at least 4 of 9 "
              "items. Kept for the years before ilc_mdsd11. unit PC, THS_PER; "
              "same age bands."),
    _ds("ilc_chmd01", "Child-specific material deprivation × age",
        "children", [0],
        notes="EU-SILC, from 2021: children lacking at least 3 of 17 "
              "child-specific items (books, outdoor leisure equipment, school "
              "trips, a meal with protein a day, ...). unit PC; age Y1-15 the "
              "headline, Y1-5, Y5-9, Y10-15, Y_LT16, ..."),
    _ds("lfsi_jhh_a", "Children living in jobless households",
        "children", [0],
        notes="LFS, % of persons in private households where no one works. "
              "indic_em SC071 children aged 0-17, SC072 people aged 18-59 "
              "(SC073 women, SC074 men)."),
    _ds("ilc_mdho06a", "Severe housing deprivation × age × sex × poverty",
        "children", [0],
        notes="EU-SILC to 2023: an overcrowded dwelling with at least one "
              "housing deprivation (leaking roof, no bath or toilet, too "
              "dark). unit PC; age Y_LT18, Y_LT6, Y6-11, Y12-17, TOTAL, ...; "
              "rskpovth TOTAL, B_60 below / A_60 above the poverty threshold."),
    _ds("ilc_mdho01c", "Children in a dwelling with a leaking roof, damp or rot",
        "children", [0],
        notes="EU-SILC to 2023, % of children. age Y_LT18, Y_LT6, Y6-11, "
              "Y12-17; rskpovth TOTAL, B_60, A_60."),
    _ds("ilc_caindformal", "Children in formal childcare or education × age × hours",
        "children", [0],
        notes="EU-SILC, from 2005, % of the age group. age Y_LT3 under 3 (the "
              "Barcelona target), Y3-CSA 3 to compulsory school age, CSA1-Y12; "
              "duration H0 none, H1-29 1 to 29 hours a week, H_GE30 30 hours "
              "or more. Participation = 100 - H0."),
    _ds("ilc_caparents", "Children cared for only by their parents × age",
        "children", [0],
        notes="EU-SILC, from 2005, % of the age group. age Y_LT3, Y3-CSA, "
              "CSA-Y12, CSA1-Y12."),
    _ds("educ_uoe_enra10", "Pupils aged 4 to compulsory school age in early education",
        "children", [0],
        notes="UOE, from 1998, % of the age group; sex. The long series; "
              "educ_uoe_enra21 is the same from age 3 (the 2030 target), from "
              "2013."),
    _ds("educ_uoe_enra21", "Pupils aged 3 to compulsory school age in early education",
        "children", [0],
        notes="UOE, from 2013, % of the age group (EU 2030 target 96%); sex."),
    _ds("educ_uoe_enra22", "Pupils aged 3 to compulsory school age in early education × NUTS-2",
        "children", [2],
        notes="UOE, from 2013, % of the age group; countries and NUTS-1 "
              "regions included."),
    _ds("educ_outc_pisa", "Low-achieving and top-performing 15-year-olds (PISA)",
        "children", [0],
        notes="OECD PISA via Eurostat, waves 2000 to 2025, % of 15-year-olds. "
              "levels LOW below level 2 (the EU target is under 15%), HIGH "
              "level 5 or above; field READ reading, EF461 mathematics, SCI "
              "science; sex."),
    _ds("edat_lfse_14", "Early leavers from education and training × labour status",
        "children", [0],
        notes="LFS, from 1992, % of 18-24 year-olds with at most lower "
              "secondary education and not in education or training. "
              "wstatus POP all (the headline), EMP employed, NEMP not "
              "employed (WANT / NWANT wanting work or not); sex."),
    _ds("edat_lfse_16", "Early leavers from education and training × NUTS-2",
        "children", [2],
        notes="LFS, from 2000, % of 18-24 year-olds; sex. Countries and "
              "NUTS-1 regions included."),
    _ds("lfsi_neet_a", "Young people neither in employment nor in education (NEET)",
        "children", [0],
        notes="LFS, from 2003 (EU from 2009). age Y15-24, Y15-29; unit "
              "PC_POP % of the age group, THS_PER thousand persons; sex."),
    _ds("educ_uoe_perp04", "Pupils per teacher × education level",
        "children", [0],
        notes="UOE, from 2013, ratio (RT). isced11 ED0 early childhood "
              "(ED01 under 3, ED02 pre-primary), ED1 primary, ED2 lower "
              "secondary, ED3 upper secondary, ..."),
    _ds("educ_uoe_fini04", "Spending per pupil × education level",
        "children", [0],
        notes="UOE, from 2012, on educational institutions per full-time "
              "pupil. unit EUR, PPS (comparable across countries), NAC "
              "national currency, GDP_HAB relative to GDP per head; sector "
              "PUB public, TOT_SEC all; isced11 ED0, ED1, ED2, ED3_4, ED5-8, ..."),
    _ds("educ_uoe_fine06", "Public spending on education (% of GDP) × level",
        "children", [0],
        notes="UOE, from 2012. unit PC_GDP; isced11 ED0 early childhood, "
              "ED1 primary, ED2 lower and ED3 upper secondary, ED5-8 "
              "tertiary, ... gov_10a_exp (COFOG GF09) has the general "
              "government series back to 1995."),
    _ds("demo_minfind", "Infant mortality rates",
        "children", [0],
        notes="From 1960, per 1,000 live births (RT). indic_de INFMORRT "
              "infant (under 1), NEOMORRT neonatal (under 28 days), "
              "ENEOMORRT early neonatal, PERIMORRT perinatal, LFOEMORRT late "
              "foetal. demo_r_minfind has infant mortality by NUTS-2 from "
              "1990."),
    _ds("ilc_hch12a", "Children's general health × poverty",
        "children", [0],
        notes="EU-SILC child health module (2017, 2021, 2024), % of children "
              "under 16 by health reported for them. levels VGOOD, GOOD, "
              "FAIR, BAD, VBAD; yn_arope TOTAL, YES_AROPE / NO_AROPE at risk "
              "of poverty or social exclusion or not."),
    _ds("ilc_hch14a", "Children with unmet medical or dental needs × poverty",
        "children", [0],
        notes="EU-SILC child health module (2017, 2021, 2024). hlthcare "
              "HC_MED medical, HC_DENT dental; unit PC % of children with a "
              "need, PC_POP % of all children; yn_arope TOTAL, YES_AROPE, "
              "NO_AROPE."),
    _ds("tran_sf_roadus", "Persons killed in road accidents × age × sex × role",
        "children", [0],
        notes="CARE database, from 1999. age Y_LT15 children, Y15-17, "
              "Y18-24, ... TOTAL; pers_cat DRIV driver, PAS passenger, PED "
              "pedestrian, TOTAL; unit NR deaths, P_MHAB per million "
              "inhabitants; sex."),
    _ds("crim_hom_vage", "Victims of homicide and sexual exploitation × age × sex",
        "children", [0],
        notes="Police-recorded, from 2008. iccs ICCS0101 intentional "
              "homicide, ICCS0302 sexual exploitation; age Y_LT15, Y_LT18, "
              "Y_GE18, ... TOTAL; unit NR, P_HTHAB per 100,000. Recording "
              "rules differ between countries: compare a country with its "
              "own past."),
    _ds("crim_thb_vsage", "Registered victims of trafficking in human beings × age × sex",
        "children", [0],
        notes="From 2013, number (NR). age Y_LT18 children, Y_GE18, TOTAL; "
              "sex. Registered victims: identification effort drives the "
              "count."),
    _ds("gbv_ch_age", "Women who experienced sexual violence in childhood × age",
        "children", [0],
        notes="EU-GBV survey, one wave (2021): % of women by their age now "
              "(Y18-29 ... Y65-74, Y18-74 all), so younger and older "
              "cohorts' childhoods can be compared. No EU aggregate."),
    _ds("gbv_ch_phps",
        "Women who experienced physical or psychological violence by parents in childhood",
        "children", [0],
        notes="EU-GBV survey, one wave (2021), % of women aged 18-74. perp "
              "FAT father, MOT mother, PAR either parent."),
    _ds("migr_asyunaa", "Unaccompanied minors applying for asylum × citizenship",
        "children", [0],
        notes="From 2008, persons (PER). age Y_LT14, Y14-15, Y16-17, TOTAL; "
              "citizen ISO-2 or TOTAL; sex."),
    _ds("spr_exp_ffa", "Social protection spending on families and children × benefit",
        "children", [0],
        notes="ESSPROS, from 1990. spdep SPR all family/children benefits, "
              "CASH (CASH_P_FAM_ALL family or child allowances, "
              "CASH_P_MNTCHB income around childbirth, CASH_P_PARL parental "
              "leave, CASH_LUMP_BRTH birth grants, ...), KND in kind "
              "(KND_CHDC child day care, KND_ACCOM accommodation, KND_HOM "
              "home help, ...); spdepm MT means-tested, NMT not, TOTAL; unit "
              "PC_GDP % of GDP, PPS_HAB per inhabitant, MIO_EUR, ..."),

    # ── What debates cite (NUTS-0) ──────────────────────────────
    # The figures speakers in the European Parliament quote and fact checks
    # could not find (claims read by hand in December 2026): monthly
    # inflation and unemployment, the deficit and debt, minimum wages and the
    # pay gap, energy prices and where the gas comes from, emissions,
    # returns of people ordered to leave, farm incomes. Each is a country
    # table; the label and notes say it in the words a question uses.
    _ds("gov_10dd_edpt1", "Government deficit and debt (excessive deficit procedure)",
        "government", [0],
        notes="The budget deficit or surplus and the public debt as the EU's "
              "fiscal rules count them. na_item B9 net lending (+) / net "
              "borrowing (-), the deficit or surplus; GD gross debt; D41PAY "
              "interest paid; B1GQ GDP; sector S13 general government (S1311 "
              "central, S1312 state, S1313 local, S1314 social security); "
              "unit PC_GDP % of GDP, MIO_EUR, MIO_NAC."),
    _ds("irt_lt_mcby_m", "Long-term government bond yields (monthly)",
        "government", [0], update_freq=MONTHLY, time_unit="month",
        notes="The cost of government borrowing: the 10-year government bond "
              "yield of the EMU convergence criterion, % a year. int_rt MCBY."),
    _ds("prc_hicp_minr", "Inflation: consumer prices, monthly (HICP)",
        "prices", [0], update_freq=MONTHLY, time_unit="month",
        notes="Consumer price inflation month by month, the figure in the "
              "news. unit RCH_A annual rate of change (%), RCH_M monthly rate, "
              "RCH_MV12MAVR 12-month average rate, I15 / I25 index; coicop18 "
              "TOTAL all items, FOOD food incl. alcohol and tobacco, NRG "
              "energy, ELC_GAS electricity and gas, SERV services, IGD_NNRG "
              "non-energy industrial goods, TOT_X_NRG_FOOD core, CP01 ... CP13 "
              "divisions (CP01 food, CP04 housing, CP07 transport). ECOICOP "
              "ver. 2, from 1996."),
    _ds("une_rt_m", "Unemployment rate, monthly × age × sex",
        "labour", [0], update_freq=MONTHLY, time_unit="month",
        notes="Unemployment and youth unemployment month by month. age TOTAL "
              "15-74, Y_LT25 under 25 (youth), Y25-74; unit PC_ACT % of the "
              "labour force, THS_PER thousand persons; s_adj SA seasonally "
              "adjusted, NSA, TC trend; sex."),
    _ds("lfsi_emp_a", "Employment rate × age × sex",
        "labour", [0],
        notes="How many people work: indic_em EMP_LFS employment, ACT active "
              "population; age Y20-64 (the EU target's), Y15-64, Y15-24, "
              "Y15-29, Y25-54, Y55-64; unit PC_POP % of the age group, "
              "THS_PER thousand persons; sex."),
    _ds("jvs_q_r21", "Job vacancies × activity (quarterly)",
        "labour", [0], update_freq=QUARTERLY, time_unit="quarter",
        notes="Open jobs employers cannot fill. indic_em JOBVAC vacancies, "
              "JOBOCC occupied posts, JVR job vacancy rate (%), JVRCH_Q change "
              "on the quarter; nace_r2_1 activity (NACE Rev. 2.1); sizeclas "
              "TOTAL, GE10 ten employees or more; s_adj."),
    _ds("earn_mw_cur", "Minimum wage, monthly (half-yearly)",
        "labour", [0], update_freq=HALF_YEARLY, time_unit="half-year",
        notes="The statutory national minimum wage per month, in January and "
              "July, for the countries that have one. currency EUR, NAC "
              "national currency, PPS purchasing power standards."),
    _ds("earn_gr_gpgr2", "Gender pay gap × activity",
        "labour", [0],
        notes="How much less women earn per hour than men, % of men's average "
              "gross hourly earnings (unadjusted). nace_r2 B-S_X_O the "
              "headline (industry, construction and services except public "
              "administration), and each activity."),
    _ds("earn_nt_taxwedge", "Tax wedge on labour costs",
        "tax", [0],
        notes="Income tax and social contributions as % of what a worker "
              "costs an employer, for a single person without children on "
              "two-thirds of the average wage. unit RT %."),
    _ds("ilc_mdes01", "Unable to keep their home adequately warm × household",
        "social", [0],
        notes="Energy poverty: the share of people who cannot afford to keep "
              "their home warm. hhcomp TOTAL and household types; rskpovth "
              "TOTAL, B_60 below the poverty threshold, A_60 above; unit PC %."),
    _ds("ilc_pnp13", "Gender pension gap",
        "social", [0],
        notes="How much lower women's pensions are than men's, % (statinfo "
              "AVG mean). age Y65-79 (the headline), Y65-74, Y_GE65."),
    _ds("ilc_di12", "Income inequality: Gini coefficient",
        "social", [0],
        notes="Inequality of disposable household income, 0 (equal) to 100. "
              "statinfo GINI_HND; age TOTAL, Y_LT18."),
    _ds("env_air_gge", "Greenhouse gas emissions × source sector",
        "environment", [0],
        notes="Climate-changing emissions as reported to the UN. airpol GHG "
              "all greenhouse gases (CO2 equivalent), CO2, CH4 methane, N2O, "
              "fluorinated gases; src_crf TOTX4_MEMO total without land use, "
              "CRF1A1 energy industries, CRF1A3 transport, CRF1A4 households "
              "and services, CRF2 industrial processes, CRF3 agriculture, "
              "CRF5 waste, ...; unit MIO_T / THS_T tonnes."),
    _ds("env_wasmun", "Municipal waste and recycling",
        "environment", [0],
        notes="Household and similar waste. wst_oper GEN generated, RCY "
              "recycled, RCY_M material recycling, RCY_C_D composting, RCV_E "
              "energy recovery, DSP_L_OTH landfill; unit KG_HAB kg per person, "
              "THS_T thousand tonnes."),
    _ds("nrg_ind_ren", "Renewable energy share",
        "energy", [0],
        notes="Share of energy from renewable sources, % of gross final "
              "consumption. nrg_bal REN overall (the EU target's), REN_ELC "
              "electricity, REN_HEAT_CL heating and cooling, REN_TRA "
              "transport."),
    _ds("nrg_ind_id", "Energy import dependency",
        "energy", [0],
        notes="How much of a country's energy is imported: net imports as % "
              "of gross available energy. siec TOTAL, G3000 natural gas, "
              "O4100_TOT crude oil, C0000X0350-0370 solid fossil fuels (coal)."),
    _ds("nrg_ti_gas", "Natural gas imports × country of origin",
        "energy", [0],
        notes="Where the gas comes from, Russia included. partner RU Russia, "
              "NO Norway, US United States, DZ Algeria, QA Qatar, AZ "
              "Azerbaijan, TOTAL, ...; siec G3000 natural gas, G3200 LNG; "
              "unit MIO_M3 million m3, TJ_GCV terajoules."),
    _ds("nrg_pc_204", "Electricity prices for households (half-yearly)",
        "energy", [0], update_freq=HALF_YEARLY, time_unit="half-year",
        notes="What households pay per kWh. tax I_TAX all taxes included, "
              "X_VAT without VAT, X_TAX without taxes; nrg_cons KWH2500-4999 "
              "the middle band, TOT_KWH all; currency EUR, NAC, PPS."),
    _ds("nrg_pc_202", "Gas prices for households (half-yearly)",
        "energy", [0], update_freq=HALF_YEARLY, time_unit="half-year",
        notes="What households pay for gas. unit KWH per kWh, GJ_GCV per "
              "gigajoule; tax I_TAX, X_VAT, X_TAX; nrg_cons GJ20-199 the "
              "middle band, TOT_GJ all; currency EUR, NAC, PPS."),
    _ds("nrg_pc_205", "Electricity prices for businesses (half-yearly)",
        "energy", [0], update_freq=HALF_YEARLY, time_unit="half-year",
        notes="What industry and other non-household consumers pay per kWh. "
              "nrg_cons MWH500-1999 a middle band, MWH_GE150000 the largest, "
              "TOT_KWH all; tax I_TAX, X_VAT, X_TAX; currency EUR, NAC, PPS."),
    _ds("nrg_bal_peh", "Electricity production × fuel",
        "energy", [0],
        notes="How electricity is made: coal, gas, nuclear, wind, solar. "
              "nrg_bal GEP gross electricity production; siec TOTAL, "
              "C0000X0350-0370 solid fossil fuels (coal), G3000 natural gas, "
              "N900H nuclear, RA100 hydro, RA300 wind, RA410 / RA420 solar, "
              "O4000XBIO oil, ...; unit GWH, KTOE, TJ."),
    _ds("migr_asytpspop", "Temporary protection: beneficiaries per thousand people (monthly)",
        "migration", [0], update_freq=MONTHLY, time_unit="month",
        notes="People from Ukraine (and others) under temporary protection at "
              "the end of the month, per thousand inhabitants of the host "
              "country (multiply by its population for a count). citizen UA "
              "Ukraine, EXT_EU27_2020 non-EU, TOTAL."),
    _ds("migr_eiord", "Ordered to leave the EU × citizenship",
        "migration", [0],
        notes="Non-EU nationals found to be staying illegally and ordered to "
              "leave, persons a year (PER). citizen ISO-2 or TOTAL; age; sex. "
              "With migr_eirtn it gives the return rate."),
    _ds("migr_eirtn", "Returned after an order to leave × citizenship",
        "migration", [0],
        notes="Non-EU nationals who actually left after an order, persons a "
              "year (PER). c_dest THRD returned to a non-EU country, TOTAL; "
              "citizen; age; sex. Returned / ordered (migr_eiord) is the "
              "return rate."),
    _ds("proj_23ndbi", "Population projections to 2100",
        "population", [0], update_freq="3 years",
        notes="Eurostat's projections (EUROPOP2023). projection BSL baseline, "
              "LFRT/LMRT/LMIGR/NMIGR/HMIGR variants; indic_de JAN population, "
              "PC_Y65_MAX / PC_Y80_MAX share aged 65+ / 80+, OLDDEP1 old-age "
              "dependency, MEDAGEPOP median age, LBIRTH births, DEATH deaths, "
              "NMIGRAT net migration."),
    _ds("aact_eaa06", "Farm income (agricultural income indicators)",
        "agriculture", [0],
        notes="Farmers' income: indic_agr IND_A real factor income per annual "
              "work unit (indicator A, the one usually quoted), IND_B, IND_C; "
              "unit I15 / I20 index, CLV15_EUR_AWU / CLV20_EUR_AWU euros per "
              "annual work unit at constant prices."),
    _ds("aact_eaa01", "Agriculture: farm output, subsidies and costs",
        "agriculture", [0],
        notes="Economic accounts for agriculture at current prices. "
              "indic_agr PRD_BP production at basic prices, PRD_PP at "
              "producer prices, SUB subsidies on products, TAX taxes on "
              "products; am_item each crop, animal, input, subsidy and income "
              "item; unit MIO_EUR, MIO_NAC, MIO_PPS."),
    _ds("hlth_ehis_cd1e", "Chronic diseases: share of people reporting one",
        "health", [0], update_freq="6 years",
        notes="European Health Interview Survey, 2014 and 2019 waves. hlth_pb "
              "DIAB diabetes, HBLPR high blood pressure, ASTHMA, DPR_CHR "
              "depression, HRT_CHR_ATK heart attack, STRK_CHR stroke, ...; "
              "unit PC %; age; sex; isced11 education."),
    _ds("tour_occ_nim", "Nights spent at tourist accommodation (monthly)",
        "tourism", [0], update_freq=MONTHLY, time_unit="month",
        notes="Tourism month by month. c_resid DOM residents, FOR "
              "non-residents, TOTAL; nace_r2 I551 hotels, I551-I553 all "
              "accommodation; unit NR nights, PCH_SM change on the same month "
              "a year before, PCH_SM_19 on the same month of 2019."),

    # ── Tax revenue (NUTS-0, OECD) ──────────────────────────────
    # Which countries collect a wealth tax and how much it raises, and the
    # total it is set against. Own CronJob: see OWN_JOB_SOURCES.
    _oecd("oecd_tax_revenue",
          "Tax revenue: total, property and net-wealth taxes (OECD)",
          notes="standard_revenue _T total, T_4000 property, T_4100 recurrent "
                "on immovable property, T_4200 recurrent on net wealth "
                "(T_4210 individuals, T_4220 corporations), T_4300 estate, "
                "inheritance and gift; sector S13 general government and "
                "subsectors S1311-S1315; unit_measure PT_B1GQ % of GDP, "
                "PT_OTR_SECTOR % of the sector's total tax revenue, XDC "
                "national currency and USD (x 10^unit_mult), currency names "
                "the currency. Yearly from 1990; Cyprus is not covered. In "
                "2023-24 only ES and FR among member states report T_4210; "
                "most other T_4200 revenue is T_4220 (companies) or unsplit."),

    # ── Tax havens and effective tax (NUTS-0, EU Tax Observatory) ──
    # The money a wealth tax would have to reach, and how little some
    # bases pay today. Own CronJob: see OWN_JOB_SOURCES.
    _taxobs("taxobs_offshore_wealth",
            "Offshore financial wealth by owning country (EU Tax Observatory)",
            theme="wealth",
            citation="Faye, Godar, Moura, Zucman (2025), Offshore Financial "
                     "Wealth 2001-2023 (version September 2025).",
            notes="USD billions. indicator: where it is held (americ, asian, "
                  "europe tax havens; swiss), total held offshore by the "
                  "country's residents; total_attracted is what a financial "
                  "centre holds for everyone else."),
    _taxobs("taxobs_profit_shifting",
            "Profits shifted to tax havens and corporate tax lost (EU Tax Observatory)",
            theme="tax",
            citation="Torslov, Wier, Zucman, Gidron (2024), Profit Shifting by "
                     "Multinational Enterprises (version November 2024).",
            notes="counterpart World, EU_Havens, Non_EU_Havens. indicator "
                  "profits_shifted and tax_lost in USD billions, corp_tax_lost "
                  "as a fraction of corporate tax collected (0.21 = 21%); for "
                  "a tax haven shifted_profits, tax_won, corp_tax_gain."),
    _taxobs("taxobs_effective_tax",
            "Effective tax rates on capital, labour and profits (EU Tax Observatory)",
            theme="tax",
            citation="Bachas, Moriana-Armendariz (2024), Effective Tax Rates on "
                     "Capital and Labor 1965-2021 (version November 2024).",
            notes="Fractions (0.27 = 27%): tax revenue over the base in the "
                  "national accounts. indicator Capital_tax_rate, "
                  "Labor_tax_rate, Corporate_tax_rate, Total_tax_NDP (all "
                  "taxes over net domestic product)."),

    # ── Human development (NUTS-0, UNDP) ────────────────────────
    # The countries page's development figure. Each report recomputes the
    # whole series, so a sync reloads it.
    _undp("undp_hdi",
          "Human Development Index (UNDP)",
          notes="indicator hdi: the Human Development Index, 0 to 1, a "
                "country's life expectancy, schooling and income per head "
                "together, every year from 1990; hdi_rank: its rank among "
                "the countries of the report, for the report's newest year "
                "only (1 is the highest)."),
]


#: The slice the Atlas opens a dataset on, as {dimension: code}, where the
#: picker's own choice (totals first, rates over counts, then the richest
#: slice) would not be the one a reader means. Children's poverty is about
#: age Y_LT18 in %, but the richest slice is everyone in thousands. Partial
#: entries are fine: the dimensions left out are the picker's.
HEADLINES: dict[str, dict[str, str]] = {
    "ilc_peps01n": {"age": "Y_LT18", "sex": "T", "unit": "PC"},
    "ilc_peps01": {"age": "Y_LT18", "sex": "T", "unit": "PC"},
    "ilc_li02": {"age": "Y_LT18", "sex": "T", "unit": "PC",
                 "rskpovth": "B_60", "statinfo": "MED_EI"},
    "ilc_li10": {"age": "Y_LT18", "sex": "T", "unit": "PC",
                 "rskpovth": "B_60", "statinfo": "MED_EI"},
    "ilc_mdsd11": {"age": "Y_LT18", "sex": "T", "unit": "PC"},
    "ilc_mddd11": {"age": "Y_LT18", "sex": "T", "unit": "PC"},
    "ilc_chmd01": {"age": "Y1-15"},
    "lfsi_jhh_a": {"indic_em": "SC071"},
    "ilc_mdho06a": {"age": "Y_LT18", "sex": "T", "rskpovth": "TOTAL"},
    "ilc_mdho01c": {"age": "Y_LT18", "rskpovth": "TOTAL"},
    "ilc_caindformal": {"age": "Y_LT3", "duration": "H0"},
    "ilc_caparents": {"age": "Y_LT3"},
    "educ_outc_pisa": {"levels": "LOW", "field": "EF461", "sex": "T"},
    "edat_lfse_14": {"wstatus": "POP", "sex": "T"},
    "lfsi_neet_a": {"age": "Y15-29", "sex": "T", "unit": "PC_POP"},
    "educ_uoe_perp04": {"isced11": "ED1"},
    "educ_uoe_fini04": {"isced11": "ED1", "sector": "TOT_SEC", "unit": "PPS"},
    "educ_uoe_fine06": {"isced11": "ED02-8"},
    "demo_minfind": {"indic_de": "INFMORRT"},
    "ilc_hch12a": {"levels": "VGOOD", "yn_arope": "TOTAL"},
    "ilc_hch14a": {"hlthcare": "HC_MED", "yn_arope": "TOTAL", "unit": "PC_POP"},
    "tran_sf_roadus": {"age": "Y_LT15", "sex": "T", "pers_cat": "TOTAL",
                       "unit": "P_MHAB"},
    "crim_hom_vage": {"iccs": "ICCS0101", "age": "Y_LT18", "sex": "T",
                      "unit": "P_HTHAB"},
    "crim_thb_vsage": {"age": "Y_LT18", "sex": "T"},
    "gbv_ch_age": {"age": "Y18-74"},
    "gbv_ch_phps": {"perp": "PAR"},
    "migr_asyunaa": {"age": "TOTAL", "sex": "T", "citizen": "TOTAL"},
    "spr_exp_ffa": {"spdep": "SPR", "spdepm": "TOTAL", "spscheme": "TOTAL",
                    "unit": "PC_GDP"},
    "demo_pjanind": {"indic_de": "PC_Y0_17"},
    "demo_find": {"indic_de": "TOTFERRT"},
}


def find(code: str) -> Dataset | None:
    for d in SEED_DATASETS:
        if d.code == code:
            return d
    return None
