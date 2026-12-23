"""The stored sources the raw-layer checks cover, and where their synthetic transform fixtures are; shared by
test_raw_layer.py and test_rules_seen_failing.py."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "transform" / "raw_records"

# Every stored source with a transform fixture, listed so each one is a test case of its own. Left out:
# cdc_nhsn_hrd, whose fixture carries only the fields its dbt models read (fewer than its contract requires of a
# load); tests/test_source_cdc_nhsn_hrd.py checks its raw layer on a full layout. Live-only sources (read live,
# never stored) have no raw layer.
STORED = (
    "cdc_abcs_group_a_strep",
    "cdc_abcs_group_b_strep",
    "cdc_abcs_haemophilus_influenzae",
    "cdc_abcs_meningococcal",
    "cdc_abcs_pneumococcal",
    "cdc_adult_vax_coverage",
    "cdc_arbonet_eee",
    "cdc_arbonet_jcv",
    "cdc_arbonet_lac",
    "cdc_arbonet_pow",
    "cdc_arbonet_sle",
    "cdc_arbonet_wnv",
    "cdc_arln_cauris",
    "cdc_atlasplus_hiv_historic",
    "cdc_atlasplus_sti",
    "cdc_beam_report",
    "cdc_covid_adult_coverage",
    "cdc_covid_variants",
    "cdc_fluvaxview_coverage",
    "cdc_fluview_ilinet",
    "cdc_foodnet_annual",
    "cdc_haicviz_candidemia",
    "cdc_haicviz_cdi",
    "cdc_haicviz_isa",
    "cdc_haicviz_mugsi",
    "cdc_heptracker",
    "cdc_hiv_diagnoses_characteristics",
    "cdc_hiv_prevalence_characteristics",
    "cdc_hiv_surveillance_report",
    "cdc_lyme_county",
    "cdc_lyme_county_1992_2007",
    "cdc_lyme_county_2008_2021",
    "cdc_nhanes_id_prevalence",
    "cdc_nhsn_ar_hai",
    "cdc_nis_child_coverage",
    "cdc_nis_teen_coverage",
    "cdc_nndss_annual_tables",
    "cdc_nndss_weekly",
    "cdc_nors_outbreaks",
    "cdc_nrevss_positivity",
    "cdc_nssp_ed_trajectories",
    "cdc_nssp_lab_positivity",
    "cdc_nwss_wval",
    "cdc_respnet",
    "cdc_rsv_adult_coverage",
    "cdc_schoolvaxview_kindergarten",
    "cdc_sti_annual",
    "cdc_sti_state_rates",
    "cdc_svi_county",
    "cdc_tb_age_group",
    "cdc_tb_race_ethnicity",
    "cdc_tb_reporting_areas",
    "census_county_pop",
    "census_state_pop_age",
    "cms_hai_national",
    "cms_hai_state",
    "hhs_hospital_capacity_facility",
    "nchs_covid_deaths_age_state",
    "nchs_covid_deaths_week_state",
    "nchs_resp_deaths_pct",
)
