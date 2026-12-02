-- Each fact's value_status is one of the labels its model contract documents (contracts/models/fct_*.odcs.yaml),
-- so a typo in a mart's CASE, or a branch that drifts from the contract's description, fails here. Returns every
-- row whose label isn't documented. When the generator turns a declared list of values into an accepted_values
-- test (#199), this moves into the model contracts.
select 'fct_cdc_nssp_lab_positivity' as model, value_status
from {{ ref('fct_cdc_nssp_lab_positivity') }}
where value_status not in (
    'published',
    '0 tests published (nothing to divide by)',
    'suppressed by CDC (fewer than 10 tests or 10 positives)',
    'not published'
)
union all
select 'fct_nchs_resp_deaths_pct', value_status
from {{ ref('fct_nchs_resp_deaths_pct') }}
where value_status not in (
    'published',
    'suppressed by NCHS (a count from 1 to 9)',
    'no death recorded in the group',
    'not published'
)
union all
select 'fct_cdc_nhsn_ar_hai', value_status
from {{ ref('fct_cdc_nhsn_ar_hai') }}
where value_status not in (
    'published',
    'not calculated: fewer than 20 isolates tested (CDC''s rule)',
    'suppressed by CDC',
    'not published: CDC gives no count and no reason'
)
union all
select 'fct_cdc_schoolvaxview_kindergarten', value_status
from {{ ref('fct_cdc_schoolvaxview_kindergarten') }}
where value_status not in (
    'published',
    'not published: the publisher''s cell is empty',
    'not published: CDC wrote ''NA'' (not applicable)',
    'not published: CDC wrote ''NReq'' (not required by the state for school entry)'
)
    and value_status not like 'not published: CDC wrote ''%'', a code CDC does not define'
