-- The fact for cdc_nwss_wval: each row's value_status agrees with its level ('published' exactly where CDC
-- published a level). The row count and the two accepted labels are the generated tests in fct_cdc_nwss_wval.yml
-- (rows_match_int_cdc_nwss_wval, value_status_declared). Returns a row for each cell whose status is wrong.
select 'value_status' as problem, coalesce(value_status, 'null') as detail
from {{ ref('fct_cdc_nwss_wval') }}
where (activity_level is null) <> (value_status <> 'published')
