-- The fact for cdc_nwss_wval keeps every row of the intermediate model, and each row's value_status is one of
-- the two labels its contract describes and agrees with its level. Returns a row for each break: a row count that
-- differs from int_cdc_nwss_wval (a filter or join added later), or a cell whose status is unknown or wrong.
with counts as (
    select
        (select count(*) from {{ ref('fct_cdc_nwss_wval') }}) as fact_rows,
        (select count(*) from {{ ref('int_cdc_nwss_wval') }}) as intermediate_rows
)
select 'row count' as problem, cast(fact_rows as varchar) as detail
from counts
where fact_rows <> intermediate_rows
union all
select 'value_status' as problem, coalesce(value_status, 'null') as detail
from {{ ref('fct_cdc_nwss_wval') }}
where value_status is null
    or value_status not in ('published', 'not published: the publisher''s cell is empty')
    or (activity_level is null) <> (value_status <> 'published')
