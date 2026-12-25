-- CDC's printed 95% interval is in order and brackets the published estimate. Returns a row for each cell where the
-- lower end is above the upper end, or the estimate is below the lower end or above the upper end. A warning, not an
-- error: the figures are CDC's and every row is kept as printed. Rows whose interval has no two ends are not read
-- here, and an end below 0 or above 100 is not returned on that account (the source contract's open question
-- 'Interval ends outside 0-100').
-- Observed on the full table (data.cdc.gov vh55-3he6, 252,501 rows, 228,492 with both ends, read 2026-12-25): 0
-- rows. The 27 intervals ending in a garbled mark have no ends on the fact; read as numbers, they break neither rule.
{{ config(severity='warn') }}

select
    vaccine, fips, season, through_month, dimension_type, dimension, coverage_estimate, ci_95
from {{ ref('fct_cdc_fluvaxview_coverage') }}
where ci_lower > ci_upper
    or coverage_estimate < ci_lower
    or coverage_estimate > ci_upper
