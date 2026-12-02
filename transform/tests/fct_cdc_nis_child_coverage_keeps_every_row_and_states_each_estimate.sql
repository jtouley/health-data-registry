-- The fact for cdc_nis_child_coverage keeps every row of the intermediate model, and each row's value_status is one
-- of the two labels its contract describes and agrees with its estimate. Returns a row for each break: a row count
-- that differs from int_cdc_nis_child_coverage (a filter or join added later), or a status that is unknown or wrong.
with counts as (
    select
        (select count(*) from {{ ref('fct_cdc_nis_child_coverage') }}) as fact_rows,
        (select count(*) from {{ ref('int_cdc_nis_child_coverage') }}) as intermediate_rows
)
select 'row count' as problem, cast(fact_rows as varchar) as detail
from counts
where fact_rows <> intermediate_rows
union all
select 'value_status' as problem, coalesce(value_status, 'null') as detail
from {{ ref('fct_cdc_nis_child_coverage') }}
where value_status is null
    or value_status not in ('published', 'no estimate: CDC published NA or nothing')
    or (coverage_percent is null) <> (value_status <> 'published')
