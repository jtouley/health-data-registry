-- Fact: NWSS wastewater viral activity level by sampling site (contracts/models/fct_cdc_nwss_wval.odcs.yaml).
-- Every row of the intermediate model, none removed and no value changed: one row per site, virus and week, with
-- clinical column names and value_status saying whether CDC published a level. Nothing is added or averaged
-- across sites, viruses or weeks, and no state figure is made from a state's sites.
select
  site,
  pathogen_target as pathogen,
  week_end,
  state_territory as state,
  counties_served,
  population_served,
  source as data_source,
  site_wval as activity_level,
  site_wval_category as activity_category,
  date_included_in_wval,
  date_updated as cdc_run_as_of,
  {{ value_status('site_wval') }} as value_status,
  _snapshot_id as snapshot_id,
  _raw_sha256 as raw_sha256
from {{ ref('int_cdc_nwss_wval') }}
