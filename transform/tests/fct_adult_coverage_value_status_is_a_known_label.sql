-- value_status is a label we write ourselves (the model contracts' derivedBy; its form is in
-- macros/flag_value_status.sql), an exact structural fact: each row's label has that form, says 'empty' exactly when
-- the estimate is empty, and names the flag exactly as published (a blank flag is no flag). Any other label means a
-- contract's derivedBy was edited without the pattern: an error. Returns the offending rows.
{% for model in ['fct_cdc_covid_adult_coverage', 'fct_cdc_rsv_adult_coverage'] %}
select '{{ model }}' as model, value_status
from {{ ref(model) }}
where value_status is null
    or not regexp_full_match(value_status, '{{ flag_value_status_pattern() }}')
    or (estimate is null) <> starts_with(value_status, 'empty')
    or case when nullif(trim(suppression_flag), '') is null then '' else suppression_flag end
        <> coalesce(regexp_extract(value_status, 'publisher flag (.+)$', 1), '')
{% if not loop.last %}union all{% endif %}
{% endfor %}
