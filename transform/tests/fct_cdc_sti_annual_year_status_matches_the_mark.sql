-- A year CDC marks with '*' carries what the mark means in year_status (read from the intermediate model's
-- year_period_mark, so its wording is the contract's footnote); every other year reads 'as published'.
select * from {{ ref('fct_cdc_sti_annual') }}
where (year like '%*') <> (year_status <> 'as published')
