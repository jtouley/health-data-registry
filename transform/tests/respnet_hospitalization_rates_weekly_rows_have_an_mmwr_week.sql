{{ config(severity='warn') }}
-- A warning that removes nothing (hard rule 2: qualify, don't decide): the weekly rows of the respiratory viruses
-- product's first port (respnet_hospitalization_rates) whose period found no MMWR week. Lining the product's ports
-- up week by week is why the port reads the calendar, so a week that stops matching shows here: CDC writing its
-- week-ending dates in another format (one try_cast can't read as a date), or a week-ending date that isn't an MMWR
-- Saturday. Season rows have no week by design and are not listed. Returns one row per weekly row without a week.
select network, season, period, site, age_group, race_ethnicity, sex, rate_type
from {{ ref('respnet_hospitalization_rates') }}
where period_grain = 'week' and mmwr_week is null
