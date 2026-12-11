-- The enteric and foodborne product's first port (enteric_nndss_weekly), an exact structural check: every row's
-- disease is one its contract names (never the fallback label, since the port keeps only those labels), and each of
-- the four counts is empty exactly where the fact's own status says it was not published, and never filled where the
-- fact marks it not reported. The checks read the fact's derived columns, not the flag, because through 2024 CDC's
-- '-' also sits beside a published number. The row count against the fact and the disease labels are the generated
-- tests in enteric_nndss_weekly.yml (rows_match_fct_cdc_nndss_weekly, disease_declared). Returns a row for each cell
-- that disagrees.
select 'disease' as problem, condition as detail
from {{ ref('enteric_nndss_weekly') }}
where disease = 'as published (see condition)'
union all
select 'week_cases', condition
from {{ ref('enteric_nndss_weekly') }}
where (week_cases is null) <> (coalesce(week_cases_status, '') <> 'published')
  or (week_cases_not_reported and week_cases is not null)
union all
select 'max_week_cases_prior_52_weeks', condition
from {{ ref('enteric_nndss_weekly') }}
where (max_week_cases_prior_52_weeks is null) <> (coalesce(max_week_cases_prior_52_weeks_status, '') <> 'published')
union all
select 'ytd_cases', condition
from {{ ref('enteric_nndss_weekly') }}
where (ytd_cases is null) <> (coalesce(ytd_cases_status, '') <> 'published')
  or (ytd_cases_not_reported and ytd_cases is not null)
union all
select 'prior_year_ytd_cases', condition
from {{ ref('enteric_nndss_weekly') }}
where (prior_year_ytd_cases is null) <> (coalesce(prior_year_ytd_cases_status, '') <> 'published')
  or (prior_year_ytd_cases_not_reported and prior_year_ytd_cases is not null)
