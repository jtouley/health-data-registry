-- Fact for cdc_schoolvaxview_kindergarten (contracts/models/fct_cdc_schoolvaxview_kindergarten.odcs.yaml): one row
-- per published estimate, every row of the latest load kept. Nothing is removed, added up or filled: each percent is
-- shown as published, CDC's code is kept wherever CDC published a code instead of a number, and value_status says
-- what that code means (from CDC's column description), or that CDC does not define it. A code is never a zero.
select
  vaccine,
  dose as dose_or_exemption_type,
  year_season as school_year,
  geography as place,
  geography_type as place_kind,
  coverage_estimate as estimate_percent,
  estimate_as_published,
  case
    when coverage_estimate is not null then 'published'
    when nullif(trim(estimate_as_published), '') is null then 'not published: the publisher''s cell is empty'
    when trim(estimate_as_published) = 'NA' then 'not published: CDC wrote ''NA'' (not applicable)'
    when trim(estimate_as_published) = 'NReq'
      then 'not published: CDC wrote ''NReq'' (not required by the state for school entry)'
    else 'not published: CDC wrote ''' || trim(estimate_as_published) || ''', a code CDC does not define'
  end as value_status,
  population_sample_size as kindergarten_enrolment,
  percent_surveyed,
  survey_type,
  foot_notes as footnotes,
  number_of_exemptions,
  coalesce(geography_type = 'National', false) as is_national_row,
  is_total_row,
  _snapshot_id as snapshot_id,
  _raw_sha256 as raw_sha256
from {{ ref('int_cdc_schoolvaxview_kindergarten') }}
