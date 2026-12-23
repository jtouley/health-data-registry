-- Weekly totals of the daily Detroit COVID-19 cases and deaths, keyed to MMWR week. A day with no number ('<16')
-- is counted in days_without_number and never added as 0; a week none of whose days has a number has no total.
-- The daily bars only: the cases chart's 7-day average rows carry no case status and are never added.
{{ config(enabled=var('live_only_models', false)) }}
with daily as (
    select 'cases' as measure, "disease_date" as day, "cases" as n, "read_date" as read_date
    from {{ ref('fct_detroit_dhd_covid_archive_daily') }}
    where "case_status" = 'Confirmed'
    union all
    select 'deaths' as measure, "death_date" as day, "deaths" as n, "read_date" as read_date
    from {{ ref('fct_detroit_dhd_covid_deaths_daily') }}
    where "case_status" = 'Confirmed'
)

select
    daily.measure,
    cal."mmwr_year",
    cal."mmwr_week",
    cal."week_start",
    cal."week_end",
    cast(sum(daily.n) as bigint) as total,
    count(daily.n) as days_with_number,
    count(*) - count(daily.n) as days_without_number,
    count(*) as days_listed,
    max(daily.read_date) as latest_read_date
from daily
inner join {{ ref('mmwr_calendar') }} as cal on daily.day between cal."week_start" and cal."week_end"
group by all
