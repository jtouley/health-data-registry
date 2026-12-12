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
select 'fct_cdc_covid_variants', value_status
from {{ ref('fct_cdc_covid_variants') }}
where value_status not in (
    'published',
    'published; CDC flags it: fewer than 10 sequences or unreliable by NCHS standards',
    'published; CDC gives no reliability flag',
    'not published: the publisher''s cell is empty'
)
union all
-- FluVaxView's labels carry CDC's code and its meaning (contracts/models/fct_cdc_fluvaxview_coverage.odcs.yaml), so
-- they are checked by their documented form rather than a fixed list.
select 'fct_cdc_fluvaxview_coverage', value_status
from {{ ref('fct_cdc_fluvaxview_coverage') }}
where value_status <> 'published'
    and value_status <> 'not published: the publisher''s cell is empty'
    and not regexp_full_match(value_status, 'not published: (CDC''s footnote . \(dataset notes\): .+|CDC''s code .+|CDC wrote ''.*'', a code its dataset notes do not list)')
