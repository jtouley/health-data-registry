{{ config(severity='warn') }}
-- Every area is printed under one heading in every weekly table, apart from the tables the contract's printedUnder
-- lists as outOfOrder, which take each area's heading from the others. A row here is an area with two headings: CDC
-- printed another week out of order (add it to outOfOrder) or moved the area. Until that is settled, those rows'
-- place levels are wrong and the listed tables lose the area's heading (#1184's review).
select
    states_key,
    states_printed_under,
    min(year * 100 + week) as first_week,
    max(year * 100 + week) as last_week,
    count(distinct year * 100 + week) as weeks
from {{ ref('int_cdc_nndss_weekly') }}
where states_printed_under is not null
group by states_key, states_printed_under
qualify count(*) over (partition by states_key) > 1
