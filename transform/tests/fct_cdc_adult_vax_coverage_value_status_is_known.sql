-- fct_cdc_adult_vax_coverage: value_status takes only the states its contract describes. 'published', or a symbol
-- the source contract declares in missingCodes, or 'nothing' for an empty text. The symbols are read from the
-- intermediate model's column metadata, which `make contracts` writes from the contract, so none is written here.
-- A warning, not an error: the load already refuses an undeclared symbol (#188), so a row here means the mart and
-- the contract disagree.
{{ config(severity='warn') }}
{%- set codes = [] -%}
{%- if execute -%}
{%- for node in graph.nodes.values() if node.resource_type == 'model' and node.name == 'int_cdc_adult_vax_coverage' -%}
{%- do codes.extend(node.columns['coverage_estimate'].meta.get('missing_codes', [])) -%}
{%- endfor -%}
{%- endif %}
select value_status, count(*) as n_rows
from {{ ref('fct_cdc_adult_vax_coverage') }}
where value_status not in (
    'published',
    {%- for c in codes %}
    'not a number: the publisher sent {{ c | replace("'", "''") }}',
    {%- endfor %}
    'not a number: the publisher sent nothing'
)
group by value_status
