-- fct_cdc_nors_outbreaks's hospitalized_status and deaths_status are each one of the labels its model contract
-- documents (contracts/models/fct_cdc_nors_outbreaks.odcs.yaml), and etiologies_listed is 0 exactly when no
-- etiology is published. Returns every row that breaks either; a source file of its own so source pull requests
-- running side by side don't edit fct_value_status_is_a_documented_label.sql.
select 'hospitalized_status' as status_column, hospitalized_status as label
from {{ ref('fct_cdc_nors_outbreaks') }}
where hospitalized_status not in ('published', 'not reported')
union all
select 'deaths_status', deaths_status
from {{ ref('fct_cdc_nors_outbreaks') }}
where deaths_status not in ('published', 'not reported')
union all
select 'etiologies_listed', cast(etiologies_listed as varchar)
from {{ ref('fct_cdc_nors_outbreaks') }}
where (etiologies_listed = 0) <> (etiology is null or trim(etiology) = '')
