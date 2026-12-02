-- The fact for cdc_fluvaxview_coverage keeps every row of the intermediate model and says why an estimate is missing
-- exactly when it is. Returns a row for each break: a row count that differs from int_cdc_fluvaxview_coverage (a
-- filter or join added later), or a status that disagrees with the estimate.
with counts as (
    select
        (select count(*) from {{ ref('fct_cdc_fluvaxview_coverage') }}) as fact_rows,
        (select count(*) from {{ ref('int_cdc_fluvaxview_coverage') }}) as intermediate_rows
)
select 'row count' as problem, cast(fact_rows as varchar) as detail
from counts
where fact_rows <> intermediate_rows
union all
select 'estimate_status' as problem, coalesce(estimate_status, 'null') as detail
from {{ ref('fct_cdc_fluvaxview_coverage') }}
where estimate_status is null
    or (coverage_estimate is null) <> (estimate_status <> 'published')
    or (coverage_estimate is null and not starts_with(estimate_status, 'not published: '))
