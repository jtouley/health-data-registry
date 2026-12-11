-- The vaccine-preventable diseases product's first port (vpd_nndss_weekly), an exact structural check: every row's
-- disease is one its contract names (never the fallback label, since the port keeps only those labels), and no count
-- CDC flagged is shown as a zero. The row count against the fact and the disease labels are the generated tests in
-- vpd_nndss_weekly.yml (rows_match_fct_cdc_nndss_weekly, disease_declared). Returns a row for each cell that
-- disagrees.
select 'disease' as problem, condition as detail
from {{ ref('vpd_nndss_weekly') }}
where disease = 'as published (see condition)'
union all
select 'week_cases', condition
from {{ ref('vpd_nndss_weekly') }}
where week_cases_flag is not null and week_cases = 0
union all
select 'max_week_cases_prior_52_weeks', condition
from {{ ref('vpd_nndss_weekly') }}
where max_week_cases_prior_52_weeks_flag is not null and max_week_cases_prior_52_weeks = 0
union all
select 'ytd_cases', condition
from {{ ref('vpd_nndss_weekly') }}
where ytd_cases_flag is not null and ytd_cases = 0
union all
select 'prior_year_ytd_cases', condition
from {{ ref('vpd_nndss_weekly') }}
where prior_year_ytd_cases_flag is not null and prior_year_ytd_cases = 0
