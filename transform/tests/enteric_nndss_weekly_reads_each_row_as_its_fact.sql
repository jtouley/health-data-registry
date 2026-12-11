-- The enteric and foodborne product's first port (enteric_nndss_weekly) against its fact, an exact structural
-- check: every row's disease is one its contract names (never the fallback label, since the port keeps only those
-- labels), and an empty count is never shown as a zero. The row count and the disease labels are the generated tests
-- in enteric_nndss_weekly.yml (rows_match_fct_cdc_nndss_weekly, disease_declared). Returns a row for each cell that
-- disagrees.
select 'disease' as problem, condition as detail
from {{ ref('enteric_nndss_weekly') }}
where disease = 'as published (see condition)'
union all
select 'week_cases', condition
from {{ ref('enteric_nndss_weekly') }}
where week_cases_flag is not null and week_cases = 0
