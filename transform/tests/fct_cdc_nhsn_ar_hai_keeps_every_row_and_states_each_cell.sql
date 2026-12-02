-- The fact for cdc_nhsn_ar_hai keeps every row of the intermediate model, carries the published 95% bounds beside
-- each percent unchanged, and says 'published' exactly where a percent is published. Returns a row for each break:
-- a row count that differs from int_cdc_nhsn_ar_hai (a filter or join added later), a bound that differs from the
-- intermediate model's in total (a swapped or dropped bound), or a status that disagrees with its percent. The
-- labels themselves are checked in fct_value_status_is_a_documented_label.
with counts as (
    select
        (select count(*) from {{ ref('fct_cdc_nhsn_ar_hai') }}) as fact_rows,
        (select count(*) from {{ ref('int_cdc_nhsn_ar_hai') }}) as intermediate_rows,
        (select count(percent_resistant_lower_95) from {{ ref('fct_cdc_nhsn_ar_hai') }}) as fact_lower,
        (select count(lower_confidence_interval) from {{ ref('int_cdc_nhsn_ar_hai') }}) as intermediate_lower,
        (select count(percent_resistant_upper_95) from {{ ref('fct_cdc_nhsn_ar_hai') }}) as fact_upper,
        (select count(upper_confidence_interval) from {{ ref('int_cdc_nhsn_ar_hai') }}) as intermediate_upper
)
select 'row count' as problem, cast(fact_rows as varchar) as detail
from counts
where fact_rows <> intermediate_rows
union all
select 'confidence bounds', cast(fact_lower as varchar) || ' / ' || cast(fact_upper as varchar)
from counts
where fact_lower <> intermediate_lower or fact_upper <> intermediate_upper
union all
select 'bound order', cast(percent_resistant as varchar)
from {{ ref('fct_cdc_nhsn_ar_hai') }}
where percent_resistant_lower_95 > percent_resistant_upper_95
union all
select 'value_status', coalesce(value_status, 'null')
from {{ ref('fct_cdc_nhsn_ar_hai') }}
where value_status is null
    or (percent_resistant is null) <> (value_status <> 'published')
