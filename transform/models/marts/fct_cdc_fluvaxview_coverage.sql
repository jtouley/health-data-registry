-- Fact for cdc_fluvaxview_coverage (contracts/models/fct_cdc_fluvaxview_coverage.odcs.yaml): one row per published
-- cell, every row of the latest load kept. Nothing is removed, added up or filled: each estimate is shown as
-- published with CDC's code and what it means wherever CDC published no number (a code is never a zero), and CDC's
-- 95% interval is kept as the text CDC wrote beside its two ends as numbers. The ends are read only where the text is
-- 'lower to upper' (the form the source contract's interval_text_form rule checks), optionally followed by a mark;
-- any other text keeps both ends empty, never a guess.
with fct as (
  select
    *,
    regexp_matches(coalesce(ci_95, ''), '^\s*-?[0-9]+(\.[0-9]+)? to -?[0-9]+(\.[0-9]+)?(\s.*)?$') as ci_is_pair
  from {{ ref('int_cdc_fluvaxview_coverage') }}
)
select
  vaccine,
  geography_type,
  geography,
  fips,
  year_season,
  through_month,
  dimension_type,
  dimension,
  coverage_estimate,
  estimate_flag,
  case
    when coverage_estimate is not null then 'published'
    when estimate_flag is not null then 'not published: ' || coalesce(estimate_flag_meaning, 'CDC wrote ''' || estimate_flag || ''', a code its dataset notes do not list')
    else 'not published: the publisher''s cell is empty'
  end as estimate_status,
  ci_95,
  case when ci_is_pair then cast(regexp_extract(ci_95, '^\s*(-?[0-9]+(\.[0-9]+)?) to ', 1) as double) end as ci_lower,
  case when ci_is_pair then cast(regexp_extract(ci_95, ' to (-?[0-9]+(\.[0-9]+)?)', 1) as double) end as ci_upper,
  case when ci_is_pair then nullif(trim(regexp_extract(ci_95, ' to -?[0-9]+(\.[0-9]+)?(.*)$', 2)), '') end as ci_mark,
  sample_size,
  is_total_row,
  _snapshot_id as snapshot_id,
  _raw_sha256 as raw_sha256
from fct
