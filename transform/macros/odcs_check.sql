{#
  One ODCS contract quality rule as a dbt test. `measure_sql` is the read path's own measurement
  (quality.measure_sql), one SELECT returning one number over {object}; `condition` is true when that number,
  named `measured`, meets the contract's bound (quality.condition_sql). The test returns a row when it does not.
  A measurement that comes back empty (NULL) raises an error, so dbt records the test as one that could not run
  (a rule error), exactly as quality.run_rules does; it is never a pass and never a data failure, and a metric error
  always holds the build. With `nothing_to_judge` (a value rule, whose NULL means the column has no values): for an
  error-severity rule the error starts "Not evaluated", so the release gate reports it apart from a metric error,
  and holds; a warn-severity rule returns a row instead, a dbt warning, because dbt skips everything behind a test
  that raises, whatever its severity. A source the weekly refresh left out (HDR_LEFT_OUT: never published, and no
  pull of it) has empty models, so its value rules return that row whatever their severity, and the release gate
  records them as warnings. The source is the one the test's own meta.contract names. An empty model of any other
  source is judged as above.
  Both strings are generated from the contract by `make contracts`; nothing here is per source.
#}
{% test odcs_check(model, measure_sql, condition, nothing_to_judge=false) %}
{%- set contract = (config.get('meta') or {}).get('contract', '') %}
{%- set source = contract.replace('contracts/', '').replace('.odcs.yaml', '') %}
{%- set left_out = fromjson(env_var('HDR_LEFT_OUT', '') or '[]') %}
{#- The join keeps one row when the rule's SQL returns none, so that reads as no number, not as a pass. #}
select measured
from (select 1) as asked
left join ({{ measure_sql | replace('{object}', model) }}) as m(measured) on true
where case
    {%- if nothing_to_judge and (config.get('severity') | lower == 'warn' or source in left_out) %}
    when measured is null then true
    {%- endif %}
    when measured is null then error(
        {%- if nothing_to_judge %}'Not evaluated: no row has a value in this column, so there was nothing to check.'
        {%- else %}'The check returned no number, so it could not be judged.'{% endif -%}
    )
    else not ({{ condition }})
end
{% endtest %}
