-- fct_cdc_nors_outbreaks's hospitalized_status and deaths_status say 'published' exactly where the count is
-- published and 'not reported' exactly where it is empty, as the model contract documents
-- (contracts/models/fct_cdc_nors_outbreaks.odcs.yaml): an empty count is never read as 0. Returns every row whose
-- status disagrees with its count; a file of its own so source pull requests running side by side don't collide.
select 'hospitalized_status' as status_column, hospitalized_status as label
from {{ ref('fct_cdc_nors_outbreaks') }}
where hospitalized_status is distinct from (case when hospitalized is null then 'not reported' else 'published' end)
union all
select 'deaths_status', deaths_status
from {{ ref('fct_cdc_nors_outbreaks') }}
where deaths_status is distinct from (case when deaths is null then 'not reported' else 'published' end)
