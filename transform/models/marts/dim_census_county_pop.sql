-- Dimension for census_county_pop (contracts/models/dim_census_county_pop.odcs.yaml): the resident population of
-- each state and county on July 1 of each year, one row per place and year, every row of the latest load kept. A
-- denominator (hard rule 11), so a dimension that facts join to by FIPS code and year, not a fact of its own. Nothing
-- is removed, added up or filled: state rows (the sum of their counties, per the source contract) are marked as
-- totals and never added to their counties.
select
  year,
  state_fips || county_fips as fips_code,
  state_fips,
  county_fips,
  sumlev as summary_level,
  case sumlev
    when '040' then 'state'
    when '050' then 'county'
    else 'not in the Census file layout: SUMLEV ' || coalesce(sumlev, 'empty')
  end as place_level,
  state_name,
  county_name,
  region as census_region,
  division as census_division,
  population,
  is_total_row,
  _snapshot_id as snapshot_id,
  _raw_sha256 as raw_sha256
from {{ ref('int_census_county_pop') }}
