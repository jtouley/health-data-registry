-- The fact for cdc_fluvaxview_coverage keeps every row of the intermediate model, says why an estimate is missing
-- exactly when it is, and reads both ends of CDC's interval text or neither. Returns a row for each break: a row
-- count that differs from int_cdc_fluvaxview_coverage (a filter or join added later), a status that disagrees with
-- the estimate, or an interval read on one end only. Ends kept as CDC printed them may be out of order or not
-- bracket the estimate; that is the publisher's figure, returned only by the warning test
-- fct_cdc_fluvaxview_coverage_intervals_bracket_the_estimate.
-- The status and one-end branches stay although the fact's unit test covers the same logic (#465): the unit test
-- runs a few made-up rows, this reads every published one, and it takes about 0.1 s on the full table (2026-12-25).
with counts as (
    select
        (select count(*) from {{ ref('fct_cdc_fluvaxview_coverage') }}) as fact_rows,
        (select count(*) from {{ ref('int_cdc_fluvaxview_coverage') }}) as intermediate_rows
)
select 'row count' as problem, cast(fact_rows as varchar) as detail
from counts
where fact_rows <> intermediate_rows
union all
select 'value_status' as problem, coalesce(value_status, 'null') as detail
from {{ ref('fct_cdc_fluvaxview_coverage') }}
where value_status is null
    or (coverage_estimate is null) <> (value_status <> 'published')
    or (coverage_estimate is null and not starts_with(value_status, 'not published: '))
union all
select 'interval ends' as problem, coalesce(ci_95, 'null') as detail
from {{ ref('fct_cdc_fluvaxview_coverage') }}
where (ci_lower is null) <> (ci_upper is null)
    or (ci_mark is not null and ci_lower is null)
