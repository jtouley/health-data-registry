-- Each stored read of MDHHS's county measles totals beside the read before it, within one year (reads of the earlier
-- dashboard stated none). The change is between two read
-- dates, never cases by date of onset; a falling total is shown as it is, with no cause given: MDHHS states none.
{{ config(enabled=var('live_only_models', false)) }}
with reads as (
    select
        "county",
        "year",
        "read_date",
        "total_cases",
        "outbreak_cases",
        "total_cases_flag",
        "outbreak_cases_flag",
        lag("total_cases_flag") over per_county as previous_total_cases_flag,
        lag("outbreak_cases_flag") over per_county as previous_outbreak_cases_flag,
        lag("read_date") over per_county as previous_read_date,
        lag("total_cases") over per_county as previous_total_cases,
        lag("outbreak_cases") over per_county as previous_outbreak_cases
    from {{ ref('fct_mdhhs_measles_county') }}
    window per_county as (partition by "county", "year" order by "read_date")
)

select
    "county",
    "year",
    "read_date",
    previous_read_date,
    "total_cases",
    previous_total_cases,
    cast("total_cases" - previous_total_cases as bigint) as change_in_total_cases,
    "total_cases_flag",
    previous_total_cases_flag,
    "outbreak_cases",
    cast("outbreak_cases" - previous_outbreak_cases as bigint) as change_in_outbreak_cases,
    "outbreak_cases_flag",
    previous_outbreak_cases_flag,
    case
        when previous_read_date is null then 'no earlier read to compare'
        when "total_cases" is null or previous_total_cases is null then 'a total has no number, so no change is worked out'
        when "total_cases" < previous_total_cases
            then 'the total fell between the two read dates; MDHHS does not say why'
        when "total_cases" > previous_total_cases
            then 'the total rose between the two read dates; not cases by date of onset'
        else 'the total is the same on both read dates'
    end as change_meaning
from reads
