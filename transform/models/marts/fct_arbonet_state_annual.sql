-- The six ArboNET facts side by side (contracts/models/fct_arbonet_state_annual.odcs.yaml): every row of each,
-- none removed, changed, added or summed, with the source it came from. What kind of place each row's state is
-- is declared once for all six (issue 667), in the contract's place_level derivedBy: 'state' for the 50 states and
-- DC, 'territory' for Puerto Rico, and 'not stated' for any other code, never a guess. A new ArboNET source is
-- added below by hand; tests/test_arbonet_union.py fails until it is.
with arbonet as (
  select 'cdc_arbonet_wnv' as source_id, * from {{ ref('fct_cdc_arbonet_wnv') }}
  union all by name
  select 'cdc_arbonet_pow' as source_id, * from {{ ref('fct_cdc_arbonet_pow') }}
  union all by name
  select 'cdc_arbonet_eee' as source_id, * from {{ ref('fct_cdc_arbonet_eee') }}
  union all by name
  select 'cdc_arbonet_lac' as source_id, * from {{ ref('fct_cdc_arbonet_lac') }}
  union all by name
  select 'cdc_arbonet_sle' as source_id, * from {{ ref('fct_cdc_arbonet_sle') }}
  union all by name
  select 'cdc_arbonet_jcv' as source_id, * from {{ ref('fct_cdc_arbonet_jcv') }}
)

select
  source_id,
  condition,
  type_of_case,
  year,
  place,
  place_key,
  -- The contract's place_level derivedBy, written exactly as transform_gen compiles it (tests/test_transform_gen.py
  -- fails if this differs from the contract): the code is compared as CDC writes it, untrimmed.
  case
    when regexp_full_match(cast("place" as varchar), 'PR') then 'territory'
    when regexp_full_match(cast("place" as varchar), 'AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY') then 'state'
    else 'not stated'
  end as place_level,
  reported_cases,
  map_band,
  is_total_row,
  snapshot_id,
  raw_sha256
from arbonet
