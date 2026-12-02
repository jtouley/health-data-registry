-- The fact for cdc_schoolvaxview_kindergarten keeps every row of the intermediate model, keeps CDC's code on every
-- row whose percent is empty, and says 'published' exactly where a percent is published. Returns a row for each
-- break: a row count that differs from int_cdc_schoolvaxview_kindergarten (a filter or join added later), an empty
-- percent whose code was lost, or a status that disagrees with its percent. The labels themselves are checked in
-- fct_value_status_is_a_documented_label.
with counts as (
    select
        (select count(*) from {{ ref('fct_cdc_schoolvaxview_kindergarten') }}) as fact_rows,
        (select count(*) from {{ ref('int_cdc_schoolvaxview_kindergarten') }}) as intermediate_rows
)
select 'row count' as problem, cast(fact_rows as varchar) as detail
from counts
where fact_rows <> intermediate_rows
union all
select 'value_status', coalesce(value_status, 'null')
from {{ ref('fct_cdc_schoolvaxview_kindergarten') }}
where value_status is null
    or (estimate_percent is null) <> (value_status <> 'published')
