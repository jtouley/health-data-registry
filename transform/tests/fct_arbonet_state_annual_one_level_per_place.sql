-- Each place in fct_arbonet_state_annual is read at one level across all six ArboNET sources (the check
-- one_level_per_place runs on generated marts; this mart is hand-written). Returns each place seen at more than one
-- level. A warning: every row is kept and the warning names the place (hard rule 2).
{{ config(severity='warn') }}
select
    place,
    count(distinct coalesce(place_level, '<none>')) as levels,
    string_agg(distinct coalesce(place_level, '<none>'), ' | ') as levels_seen
from {{ ref('fct_arbonet_state_annual') }}
where place is not null
group by place
having count(distinct coalesce(place_level, '<none>')) > 1
