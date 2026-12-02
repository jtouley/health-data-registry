-- Fact for cdc_nhsn_ar_hai (contracts/models/fct_cdc_nhsn_ar_hai.odcs.yaml): one row per published cell, every row
-- of the latest load kept. Nothing is removed, added up or filled: counts, percent resistant and its published 95%
-- confidence bounds are shown as CDC sent them, with CDC's own suppression indicator, CDC's margin ('All ...')
-- rows marked as totals, and value_status saying why a percent is empty. It qualifies and decides nothing.
select
  year,
  source as place_level,
  geography as place,
  event_type as infection_type,
  phenotype,
  age_category as age_group,
  sex,
  teaching_hospital as teaching_status,
  hospital_size,
  facility as facility_type,
  procedure as surgical_procedure,
  location as unit_type,
  isolates_tested,
  resistant_isolates,
  percent_resistant,
  lower_confidence_interval as percent_resistant_lower_95,
  upper_confidence_interval as percent_resistant_upper_95,
  suppressed as suppressed_by_cdc,
  display_tested,
  case
    when percent_resistant is not null then 'published'
    when isolates_tested < 20 then 'not calculated: fewer than 20 isolates tested (CDC''s rule)'
    when suppressed then 'suppressed by CDC'
    else 'not published: CDC gives no count and no reason'
  end as value_status,
  is_total_row,
  _snapshot_id as snapshot_id,
  _raw_sha256 as raw_sha256
from {{ ref('int_cdc_nhsn_ar_hai') }}
