-- Hand-written county dimension over CDC/ATSDR SVI (contracts/models/dim_cdc_svi_county.odcs.yaml): a covariate
-- keyed by five-digit county FIPS and the edition's year, to join beside an infectious-disease rate for the same
-- county and year (hard rule 11, ADR 0019). Every county row is kept with its ranks as published; nothing is
-- added, averaged, bucketed or filled in. The edition, year, ACS period, ranking scope and place kind are the
-- source contract's constantColumns and the place note its partialPlaces, all generated into
-- int_cdc_svi_county: this model writes no value of its own. place repeats county_fips under the name the other
-- marts join places by.
select
  county_fips,
  year,
  county_fips as place,
  place_kind,
  state_fips,
  state_abbr,
  state_name,
  county_name,
  svi_edition,
  ranking_scope,
  acs_period,
  rank_overall,
  rank_socioeconomic,
  rank_household_characteristics,
  rank_racial_ethnic_minority,
  rank_housing_transportation,
  flags_total,
  acs_population,
  acs_population_moe,
  state_name_partial_note as place_note,
  _snapshot_id,
  _raw_sha256
from {{ ref('int_cdc_svi_county') }}
