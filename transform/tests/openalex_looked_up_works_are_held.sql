-- Every work a lookup names is a row of the works table (contracts/openalex_lookups.odcs.yaml, relationships).
{{ config(enabled=var('private_tier', false)) }}
select looked.asked_id, looked.work_id
from (
  select asked_id, unnest(json_extract_string(work_ids, '$[*]')) as work_id
  from {{ ref('int_openalex_lookups') }}
) as looked
left join {{ ref('int_openalex_works') }} as works on works.work_id = looked.work_id
where works.work_id is null
