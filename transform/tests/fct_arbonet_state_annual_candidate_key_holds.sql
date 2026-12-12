-- One row per source, type of case, year and state in fct_arbonet_state_annual (its contract's candidateKey):
-- each fact's own candidate key with the source beside it. Observed, not a key CDC states, so a warning.
{{ config(severity='warn') }}
select source_id, type_of_case, year, place, count(*) as rows_with_key
from {{ ref('fct_arbonet_state_annual') }}
group by source_id, type_of_case, year, place
having count(*) > 1
