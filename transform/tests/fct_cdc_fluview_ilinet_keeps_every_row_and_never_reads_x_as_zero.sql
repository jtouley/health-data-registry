-- The fact for cdc_fluview_ilinet keeps every row of the intermediate model and says why a number is missing
-- exactly when it is: a number with CDC's X beside it, or a missing number with no reason, is returned here. Returns
-- a row for each break: a row count that differs from int_cdc_fluview_ilinet (a filter or join added later), a
-- status of any of the eleven numbers that disagrees with its number, an X sitting beside a published number (X is
-- never a zero), or a week whose staged week_end differs from the MMWR calendar's, or is empty where the calendar
-- has the week (two readings of CDC's one MMWR week rule).
{% set measures = [
    'weighted_ili_percent', 'unweighted_ili_percent', 'ili_visits_age_0_4', 'ili_visits_age_5_24',
    'ili_visits_age_25_49', 'ili_visits_age_25_64', 'ili_visits_age_50_64', 'ili_visits_age_65_plus',
    'ili_visits_total', 'providers_reporting', 'total_patient_visits',
] %}

with counts as (
    select
        (select count(*) from {{ ref('fct_cdc_fluview_ilinet') }}) as fact_rows,
        (select count(*) from {{ ref('int_cdc_fluview_ilinet') }}) as intermediate_rows
),

statuses as (
    {%- for m in measures %}
    select {{ m }} is null as empty, {{ m }}_flag as flag, {{ m }}_status as status
    from {{ ref('fct_cdc_fluview_ilinet') }}
    {%- if not loop.last %}
    union all
    {%- endif %}
    {%- endfor %}
)

select 'row count' as problem, cast(fact_rows as varchar) as detail
from counts
where fact_rows <> intermediate_rows
union all
select 'status' as problem, coalesce(status, 'null') as detail
from statuses
where status is null
    or empty <> (status <> 'published')
    or (empty and not starts_with(status, 'not published: '))
    or (not empty and flag is not null)
union all
select 'week_end' as problem, cast(week_end as varchar) as detail
from {{ ref('fct_cdc_fluview_ilinet') }}
where period_end is not null and week_end is distinct from period_end
