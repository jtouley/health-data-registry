-- fct_arbonet_state_annual keeps every row of each of the six ArboNET facts, none dropped or repeated, each row
-- named by the source it came from. Returns a row for each source whose count differs from its fact's (a filter,
-- a join or a missing source added later), and one for any row with a source this mart doesn't read.
with facts as (
    select 'cdc_arbonet_wnv' as source_id, count(*) as fact_rows from {{ ref('fct_cdc_arbonet_wnv') }}
    union all select 'cdc_arbonet_pow', count(*) from {{ ref('fct_cdc_arbonet_pow') }}
    union all select 'cdc_arbonet_eee', count(*) from {{ ref('fct_cdc_arbonet_eee') }}
    union all select 'cdc_arbonet_lac', count(*) from {{ ref('fct_cdc_arbonet_lac') }}
    union all select 'cdc_arbonet_sle', count(*) from {{ ref('fct_cdc_arbonet_sle') }}
    union all select 'cdc_arbonet_jcv', count(*) from {{ ref('fct_cdc_arbonet_jcv') }}
),
mart as (
    select source_id, count(*) as mart_rows from {{ ref('fct_arbonet_state_annual') }} group by source_id
)
select coalesce(f.source_id, m.source_id) as source_id, f.fact_rows, m.mart_rows
from facts as f
full outer join mart as m on m.source_id = f.source_id
where coalesce(f.fact_rows, -1) <> coalesce(m.mart_rows, 0)
