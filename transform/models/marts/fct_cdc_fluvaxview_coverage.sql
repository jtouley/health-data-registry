-- Fact for cdc_fluvaxview_coverage (contracts/models/fct_cdc_fluvaxview_coverage.odcs.yaml): one row per published
-- cell, every row of the latest load kept. Nothing is removed, added up or filled: each estimate is shown as
-- published with CDC's code and what it means wherever CDC published no number (a code is never a zero), and CDC's
-- 95% interval is kept as the text CDC wrote beside its two ends as numbers. The ends are read only where the
-- trimmed text has exactly the form the source contract's interval_text_form rule accepts, 'lower to upper'
-- optionally followed by ' ‡'; any other text (a garbled mark, a new suffix) keeps both ends empty, never a guess.
-- Column names follow the sibling facts (place, place_kind, value_status, period_grain), and place_key is the
-- conformed place key in dim_place's grammar, read from fips as the source contract describes it.
-- A code that is not a FIPS code, or that dim_place doesn't have, gets no key.
with fct as (
  select
    *,
    coalesce(
      regexp_full_match(trim(ci_95), '-?[0-9]+([.][0-9]+)? to -?[0-9]+([.][0-9]+)?( ‡)?'), false
    ) as ci_is_pair
  from {{ ref('int_cdc_fluvaxview_coverage') }}
),

keyed as (
  select
    fct.*,
    dim.place_key as place_key
  from fct
  left join {{ ref('dim_place') }} as dim
    on dim.place_key = case
      when fct.geography_type = 'Counties' and regexp_full_match(fct.fips, '[0-9]{5}') then 'US-' || fct.fips
      when fct.geography_type = 'States/Local Areas' and regexp_full_match(fct.fips, '[0-9]{2}') then 'US-' || fct.fips
    end
)

select
  vaccine,
  geography_type as place_kind,
  geography as place,
  fips,
  place_key,
  year_season as season,
  case when geography_type = 'Counties' then 'survey_year' else 'flu_season' end as period_grain,
  through_month,
  dimension_type,
  dimension,
  coverage_estimate,
  estimate_flag,
  case
    when coverage_estimate is not null then 'published'
    when estimate_flag is not null then 'not published: ' || coalesce(estimate_flag_meaning, 'CDC wrote ''' || estimate_flag || ''', a code its dataset notes do not list')
    else 'not published: the publisher''s cell is empty'
  end as value_status,
  ci_95,
  case when ci_is_pair then cast(regexp_extract(trim(ci_95), '^(-?[0-9]+([.][0-9]+)?) to ', 1) as double) end as ci_lower,
  case when ci_is_pair then cast(regexp_extract(trim(ci_95), ' to (-?[0-9]+([.][0-9]+)?)', 1) as double) end as ci_upper,
  case when ci_is_pair and ends_with(trim(ci_95), ' ‡') then '‡' end as ci_mark,
  sample_size,
  is_total_row,
  _snapshot_id as snapshot_id,
  _raw_sha256 as raw_sha256
from keyed
