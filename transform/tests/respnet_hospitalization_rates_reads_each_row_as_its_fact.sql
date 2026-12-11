-- The respiratory viruses product's first port (respnet_hospitalization_rates) against its fact, an exact structural
-- check: every row is a rate per 100,000, says 'published' exactly where its rate is filled, and has an MMWR week
-- exactly where its period is a date the calendar holds. The row count is the generated test in
-- respnet_hospitalization_rates.yml (rows_match_fct_cdc_respnet). Returns a row for each cell that disagrees. The unit is
-- compared trimmed, as the port's rowsWhere compares it, so a padded unit the port keeps never fails here.
select 'unit' as problem, unit as detail
from {{ ref('respnet_hospitalization_rates') }}
where trim(unit) <> 'Rate per 100,000'
union all
select 'value_status', coalesce(value_status, 'null')
from {{ ref('respnet_hospitalization_rates') }}
where (rate is null) <> (value_status <> 'published')
union all
select 'mmwr_week', period
from {{ ref('respnet_hospitalization_rates') }} as p
where (p.mmwr_week is null) <> (
    try_cast(p.period as date) is null
    or try_cast(p.period as date) not in (select week_end from {{ ref('mmwr_calendar') }})
)
