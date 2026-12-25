# Golden questions: what is left out

`questions.jsonl` is the golden question list ([how it is run](../README.md#golden-questions)). It holds no figure.
These served sources have no question yet.

## Public sources

TB and NNDSS have no question yet, because CDC prints those figures only in web pages and PDFs, which a `check`
cannot read.

| Source | Why |
|---|---|
| `cdc_tb_age_group`, `cdc_tb_race_ethnicity`, `cdc_tb_reporting_areas` | The figure is in a web page |
| `cdc_nndss_annual_tables` | The figure is in a PDF |
| `cdc_nndss_weekly` | CDC calls the weekly tables provisional |
| `cdc_arbonet_jcv`, `cdc_arbonet_lac`, `cdc_arbonet_sle` | Readable the same way as the other ArboNET files; not added yet |
| `cdc_atlasplus_sti`, `cdc_fluview_ilinet` | The publisher's file comes from a POST request, which a `check` cannot express |
| `cdc_covid_variants` | Model estimates, republished several times; no figure is marked final |
| `cdc_nhsn_admission_levels` | Holds the current year only |
| `cdc_nhsn_nursing_home_resp`, `cdc_nssp_lab_positivity` | Only recent data (from October 2024), some preliminary |
| `cdc_rsv_adult_coverage` | 2025 onward only, in seasons that reach the current year |
| `cdc_nwss_wval` | Activity levels are recalculated against a moving baseline |
| `census_ansi_county`, `census_ansi_place`, `census_ansi_state` | Internal place-code lists; no tool serves them |
| `cms_hai_national`, `cms_hai_state` | Only the latest, rolling measure periods |
| `hhs_hospital_capacity_facility` | healthdata.gov refused the request, and the catalogued host holds a copy, not the publisher's file |

## Restricted and private sources

A restricted source's licence does not allow its figures to be published (hard rule 10), and the runner refuses it
as a question. Private-store sources are left out too: they are not in the public hub release the runner reads.
